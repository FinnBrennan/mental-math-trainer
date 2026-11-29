import { DrillApp } from '../DrillApp'

export default async function Page({ searchParams }: { searchParams: Promise<{ config?: string }> }) {
  const { config } = await searchParams
  const configParam = typeof config === 'string' ? config : null
  return <DrillApp configParam={configParam} />
}
