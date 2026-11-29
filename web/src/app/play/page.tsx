import { Suspense } from 'react'
import { GameApp } from '../GameApp'

export const instant = false

async function PlayContent({ searchParams }: { searchParams: Promise<{ config?: string }> }) {
  const { config } = await searchParams
  const configParam = typeof config === 'string' ? config : null
  return <GameApp configParam={configParam} />
}

export default function Page({ searchParams }: { searchParams: Promise<{ config?: string }> }) {
  return (
    <Suspense fallback={<div>Loading...</div>}>
      <PlayContent searchParams={searchParams} />
    </Suspense>
  )
}
