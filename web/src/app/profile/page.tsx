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

type ChartPoint = {
  ts: number
  score: number
  isOutlier: boolean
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

type ProfileStats = {
  sessions_played: number
  best_score: number
  avg_score: number
  problems_played: number
  avg_latency_ms: number
  target_ms: number
  problems_per_game: number
  sessions_last_7d: number
  latency_7d_ago_ms: number | null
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

function ScoreChart({ data }: { data: ChartPoint[] }) {
  if (data.length < 2) return null

  const W = 400, H = 150
  const padL = 40, padR = 16, padT = 12, padB = 28
  const plotW = W - padL - padR
  const plotH = H - padT - padB

  const scores = data.map(d => d.score)
  const minScore = Math.min(...scores)
  const maxScore = Math.max(...scores)
  const scoreRange = Math.max(maxScore - minScore, 1)

  const minTs = data[0].ts
  const maxTs = data[data.length - 1].ts
  const tsRange = Math.max(maxTs - minTs, 1)

  const toX = (ts: number) => padL + ((ts - minTs) / tsRange) * plotW
  const toY = (s: number) => padT + plotH - ((s - minScore) / scoreRange) * plotH

  // Main line through non-outliers
  const main = data.filter(d => !d.isOutlier)
  const mainPath = main.length > 1
    ? main.map((d, i) => `${i === 0 ? 'M' : 'L'}${toX(d.ts).toFixed(1)},${toY(d.score).toFixed(1)}`).join(' ')
    : null

  // Linear regression trend line (index-based x for clean slope)
  const n = data.length
  const sumX = (n * (n - 1)) / 2
  const sumX2 = (n * (n - 1) * (2 * n - 1)) / 6
  const sumY = scores.reduce((a, b) => a + b, 0)
  const sumXY = data.reduce((a, d, i) => a + i * d.score, 0)
  const denom = n * sumX2 - sumX * sumX
  const slope = denom !== 0 ? (n * sumXY - sumX * sumY) / denom : 0
  const intercept = (sumY - slope * sumX) / n
  const ty1 = Math.max(padT, Math.min(padT + plotH, toY(intercept)))
  const ty2 = Math.max(padT, Math.min(padT + plotH, toY(slope * (n - 1) + intercept)))

  const yTicks = [minScore, Math.round((minScore + maxScore) / 2), maxScore]
  const fmtDate = (ts: number) => new Date(ts).toLocaleDateString('en-US', { month: 'short', day: 'numeric' })

  return (
    <svg viewBox={`0 0 ${W} ${H}`} className="w-full" style={{ maxWidth: W }}>
      {/* Grid lines */}
      {yTicks.map(v => (
        <line key={v} x1={padL} y1={toY(v)} x2={W - padR} y2={toY(v)} stroke="#27272a" strokeWidth="1" />
      ))}
      {/* Y labels */}
      {yTicks.map(v => (
        <text key={v} x={padL - 5} y={toY(v) + 4} fill="#52525b" fontSize="9" textAnchor="end" fontFamily="monospace">{v}</text>
      ))}
      {/* Trend line */}
      <line
        x1={toX(minTs).toFixed(1)} y1={ty1.toFixed(1)}
        x2={toX(maxTs).toFixed(1)} y2={ty2.toFixed(1)}
        stroke="#60a5fa" strokeWidth="1.5" strokeDasharray="4,3" opacity="0.7"
      />
      {/* Main line */}
      {mainPath && (
        <path d={mainPath} fill="none" stroke="#e4e4e7" strokeWidth="1.5" strokeLinejoin="round" strokeLinecap="round" />
      )}
      {/* Outlier dots */}
      {data.filter(d => d.isOutlier).map((d, i) => (
        <circle key={i} cx={toX(d.ts).toFixed(1)} cy={toY(d.score).toFixed(1)} r="2.5" fill="#3f3f46" />
      ))}
      {/* X axis labels */}
      <text x={padL} y={H - 6} fill="#52525b" fontSize="9" textAnchor="start" fontFamily="monospace">{fmtDate(minTs)}</text>
      <text x={W - padR} y={H - 6} fill="#52525b" fontSize="9" textAnchor="end" fontFamily="monospace">{fmtDate(maxTs)}</text>
    </svg>
  )
}

export default function ProfilePage() {
  const router = useRouter()
  const [profile, setProfile] = useState<Profile | null>(null)
  const [topScores, setTopScores] = useState<TopSession[]>([])
  const [chartData, setChartData] = useState<ChartPoint[]>([])
  const [totalGames, setTotalGames] = useState(0)
  const [weaknesses, setWeaknesses] = useState<Weakness[]>([])
  const [profileStats, setProfileStats] = useState<ProfileStats | null>(null)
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
          { data: statsData },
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
          supabase
            .from('profile_stats')
            .select('sessions_played, best_score, avg_score, problems_played, avg_latency_ms, target_ms, problems_per_game, sessions_last_7d, latency_7d_ago_ms')
            .eq('user_id', userId)
            .maybeSingle(),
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
        if (statsData) setProfileStats(statsData as ProfileStats)

        const sortedSessions = (sessionsData ?? [])
          .filter(s => s.started_at)
          .sort((a, b) => a.started_at!.localeCompare(b.started_at!))
          .map(s => ({ ts: new Date(s.started_at!).getTime(), score: s.score }))

        let chartPoints: ChartPoint[]
        if (sortedSessions.length >= 4) {
          const vals = [...sortedSessions.map(s => s.score)].sort((a, b) => a - b)
          const q1 = vals[Math.floor(vals.length * 0.25)]
          const q3 = vals[Math.floor(vals.length * 0.75)]
          const iqr = q3 - q1
          const lo = q1 - 1.5 * iqr
          const hi = q3 + 1.5 * iqr
          chartPoints = sortedSessions.map(s => ({ ...s, isOutlier: iqr > 0 && (s.score < lo || s.score > hi) }))
        } else {
          chartPoints = sortedSessions.map(s => ({ ...s, isOutlier: false }))
        }
        setChartData(chartPoints)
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

        {profileStats && (
          <div className="grid grid-cols-2 gap-3">
            <div className="bg-zinc-900 rounded px-4 py-3">
              <p className="text-xs text-zinc-500">Avg speed</p>
              {(() => {
                const cur = profileStats.avg_latency_ms / 1000
                const old = profileStats.latency_7d_ago_ms
                const pct = old ? Math.round((old - profileStats.avg_latency_ms) / old * 100) : null
                return (
                  <p className="text-white font-bold text-lg">
                    {cur.toFixed(2)}s
                    {pct !== null && pct !== 0 && (
                      <span className={`ml-1 text-xs font-normal ${pct > 0 ? 'text-emerald-400' : 'text-amber-500'}`}>
                        {pct > 0 ? `↓${pct}%` : `↑${Math.abs(pct)}%`}
                      </span>
                    )}
                  </p>
                )
              })()}
              <p className="text-xs text-zinc-600 mt-0.5">target {(profileStats.target_ms / 1000).toFixed(2)}s</p>
            </div>
            <div className="bg-zinc-900 rounded px-4 py-3">
              <p className="text-xs text-zinc-500">Problems solved</p>
              <p className="text-white font-bold text-lg">{profileStats.problems_played.toLocaleString()}</p>
              <p className="text-xs text-zinc-600 mt-0.5">{profileStats.problems_per_game.toFixed(0)}/game avg</p>
            </div>
            <div className="bg-zinc-900 rounded px-4 py-3">
              <p className="text-xs text-zinc-500">This week</p>
              <p className="text-white font-bold text-lg">{profileStats.sessions_last_7d} games</p>
            </div>
            <div className="bg-zinc-900 rounded px-4 py-3">
              <p className="text-xs text-zinc-500">Avg score</p>
              <p className="text-white font-bold text-lg">{profileStats.avg_score.toFixed(1)}</p>
            </div>
          </div>
        )}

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

        <div>
          <h2 className="text-xs text-zinc-500 uppercase tracking-widest mb-3">Score history</h2>
          {chartData.length >= 2 ? (
            <ScoreChart data={chartData} />
          ) : (
            <p className="text-zinc-600 text-sm">Chart appears after your second ranked game.</p>
          )}
        </div>

        <div>
          <h2 className="text-xs text-zinc-500 uppercase tracking-widest mb-3">Targeted drills</h2>
          <div className="space-y-2">
            {(() => {
              // Pipeline rank is already set by points-lost model — use it directly
              const sorted = [...weaknesses].sort((a, b) => a.rank - b.rank)
              const slots = Array.from({ length: 4 }, (_, i) => ({ priority: i + 1, w: sorted[i] ?? null }))
              return slots.map(({ priority, w }) => {
                if (!w) {
                  return (
                    <div
                      key={priority}
                      className="flex items-center justify-between bg-zinc-900 border border-zinc-900 rounded px-4 py-3"
                    >
                      <div className="flex items-center gap-3">
                        <span className="text-zinc-700 text-xs w-4">#{priority}</span>
                        <span className="text-zinc-700 text-sm">Unlock with more games</span>
                      </div>
                    </div>
                  )
                }

                const rangeStr = `${w.band_a_min}–${w.band_a_max} ${OP_SYMBOLS[w.op]} ${w.band_b_min}–${w.band_b_max}`
                const configParam = encodeConfigToQuery(buildDrillConfig(w))
                const currentStr = `${(w.avg_latency_ms / 1000).toFixed(1)}s`
                const imp = w.improvement_pct
                const baseline = w.baseline_avg_ms
                const faster = imp != null && imp > 1
                const slower = imp != null && imp < -1

                return (
                  <div
                    key={priority}
                    className="flex items-center justify-between bg-zinc-900 border border-zinc-800 rounded px-4 py-3"
                  >
                    <div className="flex items-center gap-3 min-w-0">
                      <span className="text-zinc-600 text-xs w-4 shrink-0">#{priority}</span>
                      <div className="min-w-0">
                        <p className="text-sm text-white">{OP_LABELS[w.op]}</p>
                        <p className="text-xs text-zinc-500 mt-0.5">
                          {rangeStr}
                          {baseline != null && imp != null ? (
                            <>
                              {' · '}
                              <span className="text-zinc-400">{(baseline / 1000).toFixed(1)}s</span>
                              <span className="text-zinc-600"> → </span>
                              <span className={faster ? 'text-emerald-400' : slower ? 'text-amber-500' : 'text-zinc-400'}>{currentStr}</span>
                              {(faster || slower) && (
                                <span className={`ml-1 ${faster ? 'text-emerald-400' : 'text-amber-500'}`}>
                                  {faster ? `↓${Math.round(imp)}%` : `↑${Math.round(Math.abs(imp))}%`}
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
              })
            })()}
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
