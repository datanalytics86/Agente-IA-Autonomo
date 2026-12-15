import { afterEach, describe, expect, it, vi } from 'vitest'
import { addSuppression, solicitudIso } from './endpoints'

afterEach(() => {
  vi.unstubAllGlobals()
})

describe('alta manual de supresión', () => {
  it('manda la fecha con zona y el motivo fijo en baja', async () => {
    const fetchMock = vi.fn(async () => new Response('{}', { status: 201 }))
    vi.stubGlobal('fetch', fetchMock)
    vi.stubGlobal('document', { cookie: 'csrf_token=abc123' })

    const cuando = solicitudIso('2026-12-01T15:30')
    expect(cuando).toMatch(/^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}[+-]\d{2}:\d{2}$/)

    await addSuppression({
      email: 'persona@estudio.cl',
      place_id: 'place-1',
      canal: 'otro_correo',
      solicitado_at: '2026-12-01T15:30',
      nota: 'lo pidió en la oficina',
      correo_origen: 'origen@estudio.cl',
    })

    const [url, init] = fetchMock.mock.calls[0] as [string, RequestInit]
    const body = JSON.parse(String(init.body)) as Record<string, unknown>
    expect(url).toBe('/api/compliance/suppression')
    expect(init.method).toBe('POST')
    expect(body.canal).toBe('otro_correo')
    expect(body.solicitado_at).toBe(solicitudIso('2026-12-01T15:30'))
    expect(body.reason).toBe('baja')
    expect(String(body.solicitado_at)).toMatch(/[+-]\d{2}:\d{2}$/)
    expect(body.email).toBe('persona@estudio.cl')
    expect(body.correo_origen).toBe('origen@estudio.cl')
    expect(body.origen).toBeUndefined()
    expect(body.actor_email).toBeUndefined()
  })
})
