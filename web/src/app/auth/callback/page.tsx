'use client'

import { useEffect, useState } from 'react'
import { useRouter } from 'next/navigation'
import type { Session } from '@supabase/supabase-js'
import { createClient } from '../../../lib/supabase/client'

export default function AuthCallbackPage() {
  const router = useRouter()
  const [error, setError] = useState<string | null>(null)

  useEffect(() => {
    const supabase = createClient()
    let redirected = false
    let subscription: { unsubscribe: () => void } | null = null
    let timeout: ReturnType<typeof setTimeout> | null = null

    async function handleSession(session: Session) {
      if (redirected) return
      redirected = true
      if (timeout) clearTimeout(timeout)
      if (subscription) subscription.unsubscribe()
      const { data: profile } = await supabase
        .from('profiles')
        .select('username')
        .eq('id', session.user.id)
        .single()
      router.replace(profile?.username ? '/play' : '/register')
    }

    supabase.auth.getSession().then(({ data: { session } }) => {
      if (session) {
        handleSession(session)
        return
      }
      // Token not yet processed — wait for SIGNED_IN
      const { data } = supabase.auth.onAuthStateChange((event, session) => {
        if (event === 'SIGNED_IN' && session) {
          handleSession(session)
        }
      })
      subscription = data.subscription
      timeout = setTimeout(() => {
        setError('The sign-in link may have expired. Please request a new one.')
      }, 10000)
    })

    return () => {
      redirected = true
      if (subscription) subscription.unsubscribe()
      if (timeout) clearTimeout(timeout)
    }
  }, [router])

  if (error) {
    return (
      <div className="min-h-screen bg-black text-white font-mono flex items-center justify-center px-4">
        <div className="text-center space-y-4">
          <p className="text-red-400 text-sm">{error}</p>
          <a href="/auth" className="text-zinc-400 hover:text-white text-sm underline">Request a new link</a>
        </div>
      </div>
    )
  }

  return (
    <div className="min-h-screen bg-black text-white font-mono flex items-center justify-center">
      <p className="text-zinc-400 text-sm">Signing in…</p>
    </div>
  )
}
