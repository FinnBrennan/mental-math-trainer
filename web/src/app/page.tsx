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

type UserStats = {
  username: string
  best_score: number
  total_games: number
}

export default function Page() {
  const router = useRouter()
  const [allTime, setAllTime] = useState<LeaderboardRow[]>([])
  const [daily, setDaily] = useState<LeaderboardRow[]>([])
  const [userStats, setUserStats] = useState<UserStats | null>(null)

  useEffect(() => {
    // Handle implicit flow magic link token in hash
    const hash = window.location.hash
    if (hash.includes('access_token')) {
      const supabase = createClient()
      const { data: { subscription } } = supabase.auth.onAuthStateChange(async (event, session) => {
        if (event === 'SIGNED_IN' && session) {
          subscription.unsubscribe()
          const { data: profile } = await supabase
            .from('profiles')
            .select('username')
            .eq('id', session.user.id)
            .single()
          router.replace(profile?.username ? '/play' : '/register')
        }
      })
      return () => subscription.unsubscribe()
    }
  }, [])

  useEffect(() => {
    const supabase = createClient()
    Promise.all([
      supabase.rpc('get_leaderboard', { p_period: 'alltime', p_limit: 10 }),
      supabase.rpc('get_leaderboard', { p_period: 'daily', p_limit: 10 }),
    ]).then(([{ data: at }, { data: d }]) => {
      setAllTime((at as LeaderboardRow[]) ?? [])
      setDaily((d as LeaderboardRow[]) ?? [])
    })
  }, [])

  useEffect(() => {
    const supabase = createClient()
    supabase.auth.getSession().then(async ({ data: { session } }) => {
      if (!session || session.user.is_anonymous) return
      const userId = session.user.id
      const [{ data: profile }, { data: best }, { count }] = await Promise.all([
        supabase.from('profiles').select('username').eq('id', userId).single(),
        supabase
          .from('sessions')
          .select('score')
          .eq('user_id', userId)
          .eq('mode', 'ranked')
          .order('score', { ascending: false })
          .limit(1)
          .single(),
        supabase
          .from('sessions')
          .select('*', { count: 'exact', head: true })
          .eq('user_id', userId)
          .eq('mode', 'ranked'),
      ])
      if (!profile?.username) return
      setUserStats({
        username: profile.username,
        best_score: best?.score ?? 0,
        total_games: count ?? 0,
      })
    })
  }, [])

  return (
    <div className="min-h-screen bg-black text-white font-mono flex flex-col">
      <Nav />
      <main className="flex-1 flex flex-col items-center px-6 py-8 gap-12">

        <button
          onClick={() => router.push('/play')}
          className="px-8 py-4 rounded font-mono font-bold text-xl bg-zinc-100 hover:bg-white text-black transition-colors"
        >
          {userStats ? 'Play' : 'Play as guest'}
        </button>

        {userStats && (
          <div className="w-full max-w-2xl">
            <h2 className="text-xs text-zinc-500 uppercase tracking-widest mb-3">My stats</h2>
            <div className="flex gap-8">
              <div>
                <p className="text-xs text-zinc-600 mb-1">Personal best</p>
                <p className="text-white font-bold text-lg">{userStats.best_score}</p>
              </div>
              <div>
                <p className="text-xs text-zinc-600 mb-1">Ranked games</p>
                <p className="text-white font-bold text-lg">{userStats.total_games}</p>
              </div>
            </div>
          </div>
        )}

        <div className="w-full max-w-2xl grid grid-cols-1 sm:grid-cols-2 gap-8">
          <LeaderboardTable title="All-time" rows={allTime} />
          <LeaderboardTable title="Today" rows={daily} />
        </div>

      </main>
    </div>
  )
}

function LeaderboardTable({ title, rows }: { title: string; rows: LeaderboardRow[] }) {
  return (
    <div>
      <h2 className="text-xs text-zinc-500 uppercase tracking-widest mb-3">{title}</h2>
      {rows.length === 0 ? (
        <p className="text-zinc-700 text-sm">No entries yet.</p>
      ) : (
        <div className="space-y-2">
          {rows.map(row => (
            <div key={row.username} className="flex items-center text-sm gap-3">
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
