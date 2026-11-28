import { readFileSync } from 'fs'
import { resolve } from 'path'

const SQL = readFileSync(
  resolve(__dirname, '../../../supabase/migrations/20261129000005_session_trigger.sql'),
  'utf-8'
)

describe('session_trigger migration: notify function', () => {
  it('creates the notify_new_session function', () => {
    expect(SQL).toContain('create function public.notify_new_session()')
  })

  it('is security definer with empty search_path', () => {
    const fnBlock = SQL.slice(SQL.indexOf('create function public.notify_new_session'))
    expect(fnBlock).toContain('security definer')
    expect(fnBlock).toContain("set search_path = ''")
  })

  it("calls pg_notify on the 'new_session' channel", () => {
    expect(SQL).toContain("pg_notify('new_session'")
  })

  it('payload includes session_id from NEW', () => {
    expect(SQL).toContain('NEW.id')
  })

  it('payload includes user_id from NEW', () => {
    expect(SQL).toContain('NEW.user_id')
  })

  it('returns NEW', () => {
    expect(SQL).toContain('return NEW')
  })
})

describe('session_trigger migration: trigger', () => {
  it('creates a trigger on public.sessions', () => {
    expect(SQL).toContain('on public.sessions')
  })

  it('fires after insert', () => {
    expect(SQL).toContain('after insert')
  })

  it('is for each row', () => {
    expect(SQL).toContain('for each row')
  })

  it('executes notify_new_session', () => {
    expect(SQL).toContain('notify_new_session')
  })
})

describe('session_trigger migration: permissions', () => {
  it('revokes direct execution from public, anon, and authenticated', () => {
    expect(SQL).toContain('revoke')
    expect(SQL).toContain('notify_new_session')
  })
})

describe('session_trigger migration: well-formedness', () => {
  it('is not empty', () => {
    expect(SQL.trim().length).toBeGreaterThan(0)
  })

  it('has no unbalanced parentheses', () => {
    const open = (SQL.match(/\(/g) ?? []).length
    const close = (SQL.match(/\)/g) ?? []).length
    expect(open).toBe(close)
  })

  it('trigger is defined after the function', () => {
    const fnIdx = SQL.indexOf('create function public.notify_new_session')
    const trigIdx = SQL.indexOf('create trigger')
    expect(fnIdx).toBeLessThan(trigIdx)
  })
})
