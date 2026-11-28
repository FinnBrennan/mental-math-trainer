'use client'

import { useEffect, useState } from 'react'
import { useRouter } from 'next/navigation'
import Nav from '../components/Nav'
import { createClient } from '../lib/supabase/client'

type LeaderboardRow = {
  rank: number
  username: string
  avatar_url: string | null
  best_score: number
  games_played: number
}

export default function Page() {
  const router = useRouter()
  const [allTime, setAllTime] = useState<LeaderboardRow[]>([])
  const [daily, setDaily] = useState<LeaderboardRow[]>([])
  const [loadingBoards, setLoadingBoards] = useState(true)
  const [allTimeError, setAllTimeError] = useState(false)
  const [dailyError, setDailyError] = useState(false)
  const [isAuthed, setIsAuthed] = useState(false)

  useEffect(() => {
    const supabase = createClient()

    supabase.auth.getSession().then(({ data: { session } }) => {
      setIsAuthed(!!session && !session.user.is_anonymous)
    })

    Promise.all([
      supabase.rpc('get_leaderboard', { p_period: 'alltime', p_limit: 10 }),
      supabase.rpc('get_leaderboard', { p_period: 'daily', p_limit: 10 }),
    ]).then(([{ data: at, error: atErr }, { data: d, error: dErr }]) => {
      if (atErr) { console.error('Leaderboard alltime error:', atErr); setAllTimeError(true) }
      if (dErr) { console.error('Leaderboard daily error:', dErr); setDailyError(true) }
      setAllTime((at as LeaderboardRow[]) ?? [])
      setDaily((d as LeaderboardRow[]) ?? [])
      setLoadingBoards(false)
    }).catch(() => {
      setAllTimeError(true)
      setDailyError(true)
      setLoadingBoards(false)
    })

    const { data: { subscription } } = supabase.auth.onAuthStateChange((_event, session) => {
      setIsAuthed(!!session && !session.user.is_anonymous)
    })
    return () => subscription.unsubscribe()
  }, [])

  return (
    <div className="min-h-screen bg-black text-white font-mono flex flex-col">
      <Nav />
      <main className="flex-1 flex flex-col items-center px-6 py-8 gap-12">

        <div className="flex flex-col items-center gap-3">
          <p className="text-zinc-500 text-sm font-mono">How fast can you go?</p>
          <button
            onClick={() => router.push('/play')}
            className="px-8 py-4 rounded font-mono font-bold text-xl bg-zinc-100 hover:bg-white text-black transition-colors"
          >
            {isAuthed ? 'Play' : 'Play as guest'}
          </button>
        </div>

        <div className="w-full max-w-2xl grid grid-cols-1 sm:grid-cols-2 gap-8">
          <LeaderboardTable title="All-time" rows={allTime} loading={loadingBoards} error={allTimeError} />
          <LeaderboardTable title="Today" rows={daily} loading={loadingBoards} error={dailyError} />
        </div>

      </main>
    </div>
  )
}

function LeaderboardTable({ title, rows, loading, error }: { title: string; rows: LeaderboardRow[]; loading: boolean; error?: boolean }) {
  return (
    <div>
      <h2 className="text-xs text-zinc-500 uppercase tracking-widest mb-3">{title}</h2>
      {loading ? (
        <p className="text-zinc-700 text-sm animate-pulse">Loading…</p>
      ) : error ? (
        <p className="text-red-500 text-sm">Failed to load</p>
      ) : rows.length === 0 ? (
        <p className="text-zinc-700 text-sm">No entries yet.</p>
      ) : (
        <div className="space-y-2">
          {rows.map(row => (
            <div key={row.rank} className="flex items-center text-sm gap-3">
              <span className="text-zinc-600 w-5 shrink-0">#{row.rank}</span>
              {row.avatar_url ? (
                // eslint-disable-next-line @next/next/no-img-element
                <img
                  src={row.avatar_url}
                  alt={row.username}
                  className="w-6 h-6 rounded-full object-cover border border-zinc-800 shrink-0"
                />
              ) : (
                <div className="w-6 h-6 rounded-full bg-zinc-900 border border-zinc-800 shrink-0" />
              )}
              <span className="flex-1 text-zinc-300 truncate">{row.username}</span>
              <span className="text-white font-bold shrink-0">{row.best_score}</span>
            </div>
          ))}
        </div>
      )}
    </div>
  )
}
