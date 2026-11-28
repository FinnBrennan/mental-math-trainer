'use client'

import { useEffect, useState } from 'react'
import { useRouter } from 'next/navigation'
import { createClient } from '../../../lib/supabase/client'

export default function AuthCallbackPage() {
  const router = useRouter()
  const [error, setError] = useState<string | null>(null)

  useEffect(() => {
    const supabase = createClient()
    let redirected = false

    async function handleSession() {
      if (redirected) return
      redirected = true
      const { data: { session } } = await supabase.auth.getSession()
      if (!session) { router.replace('/auth'); return }
      const { data: profile } = await supabase
        .from('profiles').select('username').eq('id', session.user.id).single()
      router.replace(profile?.username ? '/play' : '/register')
    }

    // Check if session already exists (token already processed by Supabase client init)
    supabase.auth.getSession().then(({ data: { session } }) => {
      if (session) { handleSession(); return }
      // Otherwise wait for the SIGNED_IN event (implicit flow processes hash async)
      const { data: { subscription } } = supabase.auth.onAuthStateChange((event, session) => {
        if (event === 'SIGNED_IN' && session) {
          subscription.unsubscribe()
          handleSession()
        }
      })
      // Fallback: show error if nothing fires within 10 seconds
      const timeout = setTimeout(() => {
        setError('The sign-in link may have expired. Please request a new one.')
      }, 10000)
      return () => { subscription.unsubscribe(); clearTimeout(timeout) }
    })
  }, [])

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
