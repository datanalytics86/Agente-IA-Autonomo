import { afterEach, describe, expect, it, vi } from 'vitest'
import { addSuppression } from './endpoints'

afterEach(() => {
  vi.unstubAllGlobals()
})

describe('alta manual de supresión', () => {
  it('manda canal, fecha y motivo, y no manda origen ni actor', async () => {
    const fetchMock = vi.fn(async () => new Response('{}', { status: 201 }))
    vi.stubGlobal('fetch', fetchMock)
    vi.stubGlobal('document', { cookie: 'csrf_token=abc123' })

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
    expect(body.solicitado_at).toBe('2026-12-01T15:30')
    expect(body.reason).toBe('baja')
    expect(body.email).toBe('persona@estudio.cl')
    expect(body.correo_origen).toBe('origen@estudio.cl')
    expect(body.origen).toBeUndefined()
    expect(body.actor_email).toBeUndefined()
  })
})
