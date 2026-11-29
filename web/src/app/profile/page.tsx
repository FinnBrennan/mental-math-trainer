'use client'

import { useEffect, useState } from 'react'
import { useRouter } from 'next/navigation'
import Nav from '../../components/Nav'
import { createClient } from '../../lib/supabase/client'
import { encodeConfigToQuery } from '../../lib/game/engine'
import { DEFAULT_CONFIG, type OpKey, type SessionConfig } from '../../types'

type Profile = {
  id: string
  username: string
  avatar_url: string | null
  is_public: boolean
}

type TopSession = {
  id: string
  score: number
  started_at: string | null
}

type DayScore = {
  day: string
  best: number
}

type Weakness = {
  rank: number
  op: OpKey
  band_a_min: number
  band_a_max: number
  band_b_min: number
  band_b_max: number
  avg_latency_ms: number
  sample_count: number
  improvement_pct: number | null
  baseline_avg_ms: number | null
}

const OP_LABELS: Record<OpKey, string> = {
  add: 'Addition',
  sub: 'Subtraction',
  mul: 'Multiplication',
  div: 'Division',
}

const OP_SYMBOLS: Record<OpKey, string> = {
  add: '+',
  sub: '−',
  mul: '×',
  div: '÷',
}

function buildDrillConfig(w: Weakness): SessionConfig {
  const enabled_ops = { add: false, sub: false, mul: false, div: false, [w.op]: true }
  const base = { ...DEFAULT_CONFIG, mode: 'targeted_drill' as const, enabled_ops }
  if (w.op === 'add' || w.op === 'sub') {
    return {
      ...base,
      ranges: {
        ...DEFAULT_CONFIG.ranges,
        add: { min_a: w.band_a_min, max_a: w.band_a_max, min_b: w.band_b_min, max_b: w.band_b_max },
        sub: { min_x: w.band_a_min, max_x: w.band_a_max, min_y: w.band_b_min, max_y: w.band_b_max },
      },
    }
  }
  return {
    ...base,
    ranges: {
      ...DEFAULT_CONFIG.ranges,
      mul: { min_a: w.band_a_min, max_a: w.band_a_max, min_b: w.band_b_min, max_b: w.band_b_max },
      div: { min_m: w.band_a_min, max_m: w.band_a_max, min_n: w.band_b_min, max_n: w.band_b_max },
    },
  }
}

function ScoreChart({ data }: { data: DayScore[] }) {
  const W = 400
  const H = 120

  if (data.length === 1) {
    return (
      <svg viewBox={`0 0 ${W} ${H}`} className="w-full" style={{ maxWidth: W }}>
        <circle cx={W / 2} cy={H / 2} r="4" fill="#ffffff" />
        <text x={W / 2} y={H - 4} fill="#52525b" fontSize="10" textAnchor="middle" fontFamily="monospace">
          {data[0].day.slice(5)}
        </text>
        <text x={W / 2} y={H / 2 - 12} fill="#a1a1aa" fontSize="11" textAnchor="middle" fontFamily="monospace">
          {data[0].best}
        </text>
      </svg>
    )
  }

  const padL = 44
  const padR = 16
  const padT = 16
  const padB = 32
  const plotW = W - padL - padR
  const plotH = H - padT - padB

  const maxScore = Math.max(...data.map(d => d.best), 10)

  const xs = data.map((_, i) =>
    padL + (i / (data.length - 1)) * plotW
  )
  const ys = data.map(d => padT + plotH - (d.best / maxScore) * plotH)

  const pathD = xs.map((x, i) => `${i === 0 ? 'M' : 'L'}${x.toFixed(1)},${ys[i].toFixed(1)}`).join(' ')
  const yTicks = [0, Math.round(maxScore / 2), maxScore]

  return (
    <svg viewBox={`0 0 ${W} ${H}`} className="w-full" style={{ maxWidth: W }}>
      {yTicks.map((v, i) => {
        const y = padT + plotH - (v / maxScore) * plotH
        return (
          <g key={i}>
            <line x1={padL} y1={y} x2={W - padR} y2={y} stroke="#27272a" strokeWidth="1" />
            <text x={padL - 6} y={y + 4} fill="#52525b" fontSize="10" textAnchor="end" fontFamily="monospace">{v}</text>
          </g>
        )
      })}
      <path d={pathD} fill="none" stroke="#a1a1aa" strokeWidth="1.5" strokeLinejoin="round" />
      {xs.map((x, i) => (
        <circle key={i} cx={x} cy={ys[i]} r="3" fill="#ffffff" />
      ))}
      <text x={xs[0]} y={H - 4} fill="#52525b" fontSize="10" textAnchor="middle" fontFamily="monospace">
        {data[0].day.slice(5)}
      </text>
      {data.length > 1 && (
        <text x={xs[xs.length - 1]} y={H - 4} fill="#52525b" fontSize="10" textAnchor="middle" fontFamily="monospace">
          {data[data.length - 1].day.slice(5)}
        </text>
      )}
    </svg>
  )
}

export default function ProfilePage() {
  const router = useRouter()
  const [profile, setProfile] = useState<Profile | null>(null)
  const [topScores, setTopScores] = useState<TopSession[]>([])
  const [chartData, setChartData] = useState<DayScore[]>([])
  const [totalGames, setTotalGames] = useState(0)
  const [weaknesses, setWeaknesses] = useState<Weakness[]>([])
  const [loading, setLoading] = useState(true)
  const [toggling, setToggling] = useState(false)
  const [pageError, setPageError] = useState<string | null>(null)
  const [toggleError, setToggleError] = useState<string | null>(null)

  useEffect(() => {
    const supabase = createClient()

    async function load() {
      try {
        const { data: { session } } = await supabase.auth.getSession()
        if (!session || session.user.is_anonymous) { router.replace('/auth'); return }

        const userId = session.user.id

        const [
          { data: profileData, error: profileError },
          { data: sessionsData },
          { count },
          { data: weaknessData },
          { data: topScoresData },
        ] = await Promise.all([
          supabase
            .from('profiles')
            .select('id, username, avatar_url, is_public')
            .eq('id', userId)
            .single(),
          supabase
            .from('sessions')
            .select('id, score, started_at')
            .eq('user_id', userId)
            .eq('mode', 'ranked')
            .order('started_at', { ascending: false })
            .limit(200),
          supabase
            .from('sessions')
            .select('*', { count: 'exact', head: true })
            .eq('user_id', userId)
            .eq('mode', 'ranked'),
          supabase
            .from('user_weaknesses')
            .select('rank, op, band_a_min, band_a_max, band_b_min, band_b_max, avg_latency_ms, sample_count, improvement_pct, baseline_avg_ms')
            .eq('user_id', userId)
            .order('rank', { ascending: true }),
          supabase
            .from('sessions')
            .select('id, score, started_at')
            .eq('user_id', userId)
            .eq('mode', 'ranked')
            .order('score', { ascending: false })
            .limit(5),
        ])

        if (profileError) {
          setPageError('Failed to load profile. Please refresh.')
          return
        }

        if (!profileData?.username) { router.replace('/register'); return }

        setProfile(profileData)
        setTotalGames(count ?? 0)
        setTopScores(topScoresData ?? [])
        setWeaknesses((weaknessData ?? []) as Weakness[])

        const dayMap = new Map<string, number>()
        for (const s of sessionsData ?? []) {
          const day = (s.started_at ?? '').slice(0, 10)
          if (!day) continue
          dayMap.set(day, Math.max(dayMap.get(day) ?? 0, s.score))
        }
        const sorted = [...dayMap.entries()]
          .sort(([a], [b]) => a.localeCompare(b))
          .map(([day, best]) => ({ day, best }))
        setChartData(sorted)
      } catch (err) {
        console.error('[profile] load failed:', err)
        setPageError('Something went wrong loading your profile.')
      } finally {
        setLoading(false)
      }
    }

    load()
  }, [])

  async function togglePublic() {
    if (!profile || toggling) return
    setToggleError(null)
    setToggling(true)
    const supabase = createClient()
    const next = !profile.is_public
    const { error } = await supabase
      .from('profiles')
      .update({ is_public: next })
      .eq('id', profile.id)
    if (!error) setProfile({ ...profile, is_public: next })
    else setToggleError('Failed to save. Please try again.')
    setToggling(false)
  }

  if (loading || (pageError && !profile)) {
    return (
      <div className="min-h-screen bg-black text-white font-mono">
        <Nav />
        <div className="flex items-center justify-center h-64">
          {pageError
            ? <p className="text-red-400 text-sm">{pageError}</p>
            : <p className="text-zinc-500 text-sm">Loading…</p>
          }
        </div>
      </div>
    )
  }

  if (!profile) return null

  const weaknessByRank = new Map(weaknesses.map(w => [w.rank, w]))

  return (
    <div className="min-h-screen bg-black text-white font-mono">
      <Nav />
      <main className="max-w-lg mx-auto px-6 py-8 space-y-8">

        <button
          onClick={() => router.push('/play')}
          className="w-full py-3 rounded font-mono font-bold text-lg bg-zinc-100 hover:bg-white text-black transition-colors"
        >
          Play
        </button>

        <div className="flex items-center gap-4">
          {profile.avatar_url ? (
            // eslint-disable-next-line @next/next/no-img-element
            <img
              src={profile.avatar_url}
              alt={profile.username}
              className="w-16 h-16 rounded-full object-cover border border-zinc-700"
            />
          ) : (
            <div className="w-16 h-16 rounded-full bg-zinc-900 border border-zinc-700 flex items-center justify-center text-zinc-600 text-xs">
              photo
            </div>
          )}
          <div>
            <p className="text-xl font-bold">{profile.username}</p>
            <div className="flex gap-6 mt-2">
              <div>
                <p className="text-xs text-zinc-600">Personal best</p>
                <p className="text-white font-bold text-lg">{topScores[0]?.score ?? '—'}</p>
              </div>
              <div>
                <p className="text-xs text-zinc-600">Ranked games</p>
                <p className="text-white font-bold text-lg">{totalGames}</p>
              </div>
            </div>
          </div>
        </div>

        <div>
          <h2 className="text-xs text-zinc-500 uppercase tracking-widest mb-3">Top scores</h2>
          {topScores.length === 0 ? (
            <p className="text-zinc-600 text-sm">
              No ranked games yet.{' '}
              <button onClick={() => router.push('/play')} className="text-zinc-400 underline">
                Play now
              </button>
            </p>
          ) : (
            <div className="space-y-2">
              {topScores.map((s, i) => (
                <div key={s.id} className="flex items-center text-sm">
                  <span className="text-zinc-600 w-6">#{i + 1}</span>
                  <span className="flex-1 text-white font-bold">{s.score}</span>
                  <span className="text-zinc-500 text-xs">{s.started_at?.slice(0, 10) ?? '—'}</span>
                </div>
              ))}
            </div>
          )}
        </div>

        {chartData.length > 0 && (
          <div>
            <h2 className="text-xs text-zinc-500 uppercase tracking-widest mb-3">Best score per day</h2>
            <ScoreChart data={chartData} />
          </div>
        )}

        {chartData.length === 0 && (
          <div>
            <h2 className="text-xs text-zinc-500 uppercase tracking-widest mb-3">Best score per day</h2>
            <p className="text-zinc-600 text-sm">Chart appears after your first game.</p>
          </div>
        )}

        <div>
          <h2 className="text-xs text-zinc-500 uppercase tracking-widest mb-3">Targeted drills</h2>
          <div className="space-y-2">
            {[1, 2, 3, 4].map(rank => {
              const w = weaknessByRank.get(rank)
              if (!w) {
                return (
                  <div
                    key={rank}
                    className="flex items-center justify-between bg-zinc-900 border border-zinc-900 rounded px-4 py-3"
                  >
                    <div className="flex items-center gap-3">
                      <span className="text-zinc-700 text-xs w-4">#{rank}</span>
                      <span className="text-zinc-700 text-sm">Unlock with more games</span>
                    </div>
                  </div>
                )
              }

              const rangeStr = `${w.band_a_min}–${w.band_a_max} ${OP_SYMBOLS[w.op]} ${w.band_b_min}–${w.band_b_max}`
              const configParam = encodeURIComponent(encodeConfigToQuery(buildDrillConfig(w)))
              const imp = w.improvement_pct
              const baseline = w.baseline_avg_ms
              const currentStr = `${(w.avg_latency_ms / 1000).toFixed(1)}s`
              const hasComparison = baseline != null && imp != null
              const faster = imp != null && imp > 1
              const slower = imp != null && imp < -1

              return (
                <div
                  key={rank}
                  className="flex items-center justify-between bg-zinc-900 border border-zinc-800 rounded px-4 py-3"
                >
                  <div className="flex items-center gap-3 min-w-0">
                    <span className="text-zinc-600 text-xs w-4 shrink-0">#{rank}</span>
                    <div className="min-w-0">
                      <p className="text-sm text-white">{OP_LABELS[w.op]}</p>
                      <p className="text-xs text-zinc-500 mt-0.5">
                        {rangeStr}
                        {hasComparison ? (
                          <>
                            {' · '}
                            <span className="text-zinc-400">{(baseline! / 1000).toFixed(1)}s</span>
                            <span className="text-zinc-600"> → </span>
                            <span className={faster ? 'text-emerald-400' : slower ? 'text-amber-500' : 'text-zinc-400'}>
                              {currentStr}
                            </span>
                            {(faster || slower) && (
                              <span className={`ml-1 ${faster ? 'text-emerald-400' : 'text-amber-500'}`}>
                                {faster ? `↓${Math.round(imp!)}%` : `↑${Math.round(Math.abs(imp!))}%`}
                              </span>
                            )}
                          </>
                        ) : (
                          <span> · {currentStr} avg</span>
                        )}
                      </p>
                    </div>
                  </div>
                  <button
                    onClick={() => router.push(`/drill?config=${configParam}`)}
                    className="px-3 py-1 rounded text-xs font-mono bg-zinc-100 hover:bg-white text-black transition-colors shrink-0 ml-4"
                  >
                    Drill
                  </button>
                </div>
              )
            })}
          </div>
        </div>

        <div className="pt-2 border-t border-zinc-800">
          <div className="flex items-center justify-between">
            <div>
              <p className="text-sm text-white">Show on leaderboard</p>
              <p className="text-xs text-zinc-500 mt-0.5">Makes your profile public</p>
            </div>
            <button
              onClick={togglePublic}
              disabled={toggling}
              className={`relative inline-flex h-6 w-11 items-center rounded-full transition-colors disabled:opacity-40 ${
                profile.is_public ? 'bg-zinc-200' : 'bg-zinc-700'
              }`}
            >
              <span
                className={`inline-block h-4 w-4 rounded-full bg-black transition-transform ${
                  profile.is_public ? 'translate-x-6' : 'translate-x-1'
                }`}
              />
            </button>
          </div>
          {toggleError && (
            <p className="text-red-400 text-xs mt-1">{toggleError}</p>
          )}
        </div>

      </main>
    </div>
  )
}
