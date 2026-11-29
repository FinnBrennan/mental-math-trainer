'use client'

import { useState, useEffect, useRef, useCallback } from 'react'
import { useRouter } from 'next/navigation'
import Nav from '../components/Nav'
import {
  Problem,
  KeystrokeEvent,
  AttemptRecord,
  SessionConfig,
} from '../types'
import {
  mulberry32,
  sampleOp,
  generateProblem,
  normalizeKey,
  parseConfigFromQuery,
} from '../lib/game/engine'
import { createClient, ensureAnonymousSession } from '../lib/supabase/client'
import { TelemetryBuffer } from '../lib/telemetry/buffer'

const DRILL_TOTAL = 20

interface Props {
  configParam: string | null
}

export function DrillApp({ configParam }: Props) {
  const router = useRouter()
  const config = parseConfigFromQuery(configParam)

  const [phase, setPhase] = useState<'loading' | 'playing' | 'submitting' | 'results'>('loading')
  const [completed, setCompleted] = useState(0)
  const [currentProblem, setCurrentProblem] = useState<Problem | null>(null)
  const [currentInput, setCurrentInput] = useState('')
  const [playerId, setPlayerId] = useState<string | null>(null)
  const [totalMs, setTotalMs] = useState(0)

  const rngRef = useRef<(() => number) | null>(null)
  const bufferRef = useRef<TelemetryBuffer | null>(null)
  const seedRef = useRef(0)
  const startTimeRef = useRef(0)
  const problemShownAtRef = useRef(0)
  const keystrokesRef = useRef<KeystrokeEvent[]>([])
  const seqRef = useRef(0)
  const completedRef = useRef(0)
  const hasEndedRef = useRef(false)
  const inputRef = useRef<HTMLInputElement>(null)
  const supabaseRef = useRef<ReturnType<typeof createClient> | null>(null)
  const currentProblemRef = useRef<Problem | null>(null)

  useEffect(() => {
    currentProblemRef.current = currentProblem
  }, [currentProblem])

  useEffect(() => {
    if (phase === 'playing') inputRef.current?.focus()
  }, [phase, currentProblem])

  // Auth then auto-start
  useEffect(() => {
    const client = createClient()
    supabaseRef.current = client
    ensureAnonymousSession(client)
      .then(() => client.auth.getUser())
      .then(({ data }) => {
        if (data.user) setPlayerId(data.user.id)
      })
      .catch(() => setPlayerId('offline'))
  }, [])

  useEffect(() => {
    if (playerId) startDrill()
  }, [playerId])

  const finishDrill = useCallback(async () => {
    if (hasEndedRef.current) return
    hasEndedRef.current = true
    setPhase('submitting')

    const elapsed = Date.now() - startTimeRef.current
    setTotalMs(elapsed)

    const elapsedSec = Math.max(10, Math.round(elapsed / 1000))
    const submitConfig: SessionConfig = { ...config, duration_sec: elapsedSec }

    try {
      await bufferRef.current?.submitSession(submitConfig, seedRef.current)
    } catch (e) {
      console.error('[drill] submit failed:', e)
    }

    setPhase('results')
  }, [config])

  function startDrill() {
    if (!playerId) return
    hasEndedRef.current = false
    seqRef.current = 0
    completedRef.current = 0
    keystrokesRef.current = []

    const seed = Date.now()
    seedRef.current = seed
    const rng = mulberry32(seed)
    rngRef.current = rng

    if (playerId !== 'offline' && supabaseRef.current) {
      const buffer = new TelemetryBuffer(supabaseRef.current)
      buffer.startSession()
      bufferRef.current = buffer
    } else {
      bufferRef.current = null
    }

    const firstOp = sampleOp(rng, config)
    const firstProblem = generateProblem(rng, firstOp, config)

    startTimeRef.current = Date.now()
    problemShownAtRef.current = Date.now()

    setCompleted(0)
    setCurrentProblem(firstProblem)
    setCurrentInput('')
    setPhase('playing')
    setTimeout(() => inputRef.current?.focus(), 0)
  }

  const advanceProblem = useCallback((finalInput: string) => {
    const prob = currentProblemRef.current
    const shownAt = problemShownAtRef.current
    if (!prob || !rngRef.current) return

    const now = Date.now()
    const attempt: AttemptRecord = {
      question_seq: seqRef.current,
      question_type: prob.op,
      operand_a: prob.operand_a,
      operand_b: prob.operand_b,
      display_prompt: prob.display_prompt,
      expected_answer: prob.expected_answer,
      user_final_input: finalInput,
      is_correct: true,
      shown_at: shownAt,
      solved_at: now,
      time_to_solve_ms: now - shownAt,
      keystroke_count: keystrokesRef.current.length,
      backspace_count: keystrokesRef.current.filter(k => k.is_backspace).length,
      had_paste: keystrokesRef.current.some(k => k.event_type === 'paste'),
      keystrokes: keystrokesRef.current,
    }
    bufferRef.current?.recordProblem(attempt)

    const next = completedRef.current + 1
    completedRef.current = next
    seqRef.current += 1

    if (next >= DRILL_TOTAL) {
      finishDrill()
      return
    }

    const nextOp = sampleOp(rngRef.current, config)
    const nextProblem = generateProblem(rngRef.current, nextOp, config)

    keystrokesRef.current = []
    problemShownAtRef.current = Date.now()

    setCompleted(next)
    setCurrentProblem(nextProblem)
    setCurrentInput('')
    setTimeout(() => inputRef.current?.focus(), 0)
  }, [config, finishDrill])

  const handleKeyDown = useCallback((e: React.KeyboardEvent<HTMLInputElement>) => {
    if (!problemShownAtRef.current) return
    const now = Date.now()
    const prev = keystrokesRef.current
    const ks: KeystrokeEvent = {
      keystroke_seq: prev.length,
      event_type: 'keydown',
      raw_key: e.key,
      normalized_key: normalizeKey(e.key),
      is_backspace: e.key === 'Backspace',
      client_timestamp_ms: now,
      delta_from_prev_ms: prev.length > 0 ? now - prev[prev.length - 1].client_timestamp_ms : 0,
      delta_from_question_start_ms: now - problemShownAtRef.current,
    }
    keystrokesRef.current = [...prev, ks]
  }, [])

  const handleChange = useCallback((e: React.ChangeEvent<HTMLInputElement>) => {
    if (phase !== 'playing' || !currentProblemRef.current) return
    const val = e.target.value.replace(/[^0-9]/g, '')
    setCurrentInput(val)
    if (val !== '' && parseInt(val, 10) === currentProblemRef.current.expected_answer) {
      advanceProblem(val)
    }
  }, [phase, advanceProblem])

  const handlePaste = useCallback(() => {
    if (!problemShownAtRef.current) return
    const now = Date.now()
    const prev = keystrokesRef.current
    const ks: KeystrokeEvent = {
      keystroke_seq: prev.length,
      event_type: 'paste',
      raw_key: 'paste',
      normalized_key: 'paste',
      is_backspace: false,
      client_timestamp_ms: now,
      delta_from_prev_ms: prev.length > 0 ? now - prev[prev.length - 1].client_timestamp_ms : 0,
      delta_from_question_start_ms: now - problemShownAtRef.current,
    }
    keystrokesRef.current = [...prev, ks]
  }, [])

  if (phase === 'loading') {
    return (
      <div className="min-h-screen bg-black flex flex-col">
        <Nav />
        <div className="flex-1 flex items-center justify-center">
          <p className="font-mono text-zinc-500 text-sm">Loading…</p>
        </div>
      </div>
    )
  }

  if (phase === 'results') {
    const avgSec = (totalMs / DRILL_TOTAL / 1000).toFixed(1)
    const totalSec = (totalMs / 1000).toFixed(1)
    return (
      <div className="min-h-screen bg-black flex flex-col">
        <Nav />
        <div className="flex-1 flex items-center justify-center">
          <div className="text-center space-y-8 font-mono text-white">
            <div className="space-y-1">
              <p className="text-xs text-zinc-500 uppercase tracking-widest">Drill complete</p>
              <p className="text-7xl font-bold tabular-nums">{DRILL_TOTAL}</p>
              <p className="text-zinc-500 text-sm">questions</p>
            </div>
            <div className="flex gap-10 justify-center text-sm">
              <div>
                <p className="text-zinc-600 text-xs mb-1">Total time</p>
                <p className="font-bold text-lg">{totalSec}s</p>
              </div>
              <div>
                <p className="text-zinc-600 text-xs mb-1">Avg per question</p>
                <p className="font-bold text-lg">{avgSec}s</p>
              </div>
            </div>
            <div className="flex flex-col gap-3 items-center">
              <button
                onClick={() => startDrill()}
                className="px-10 py-3 rounded font-mono font-bold text-lg bg-zinc-100 hover:bg-white text-black transition-colors"
              >
                Drill again
              </button>
              <button
                onClick={() => router.push('/profile')}
                className="px-10 py-2 rounded font-mono text-sm bg-zinc-800 hover:bg-zinc-700 text-zinc-100 transition-colors"
              >
                Back to profile
              </button>
            </div>
          </div>
        </div>
      </div>
    )
  }

  // playing / submitting
  const isSubmitting = phase === 'submitting'

  return (
    <div className="min-h-screen bg-black flex flex-col">
      <Nav />
      <div className="flex-1 flex flex-col items-center justify-center gap-10">
        <p className="font-mono text-zinc-500 text-sm tabular-nums">
          {completed} / {DRILL_TOTAL}
        </p>

        {currentProblem && (
          <p className="font-mono font-bold text-zinc-100 text-6xl sm:text-7xl tracking-tight select-none">
            {currentProblem.display_prompt}
          </p>
        )}

        <input
          ref={inputRef}
          type="text"
          inputMode="numeric"
          value={currentInput}
          onChange={handleChange}
          onKeyDown={handleKeyDown}
          onPaste={handlePaste}
          disabled={isSubmitting}
          autoFocus
          autoComplete="off"
          autoCorrect="off"
          autoCapitalize="off"
          spellCheck={false}
          className="text-4xl font-mono text-center bg-transparent border-b-2 border-zinc-600 focus:border-zinc-100 outline-none w-48 text-zinc-100 pb-1 disabled:opacity-50 transition-colors"
        />

        {isSubmitting && (
          <p className="font-mono text-zinc-500 text-sm">Saving…</p>
        )}
      </div>
    </div>
  )
}
