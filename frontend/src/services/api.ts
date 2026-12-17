import type {
  CreateRunRequest,
  CreateRunResponse,
  ResumeBody,
  ResumeRunResponse,
  RunStateResponse,
  StreamEventPayload,
} from '../types'
import { fetchEventSource } from '@microsoft/fetch-event-source'

const API_BASE = (import.meta.env.VITE_API_URL as string) || '' // Uses Vite dev proxy or custom production backend URL

function accessCodeHeader(): Record<string, string> {
  const code = typeof sessionStorage !== 'undefined' ? sessionStorage.getItem('agentgate_access_code') : null
  const headers: Record<string, string> = {}
  if (code && code.trim()) {
    headers['X-Access-Code'] = code.trim()
  }
  return headers
}

export async function checkBackendHealth(): Promise<{ status: string; service: string; version: string }> {
  const res = await fetch(`${API_BASE}/health`, { headers: accessCodeHeader() })
  if (!res.ok) {
    throw new Error(`Health check failed with status ${res.status}`)
  }
  return res.json()
}

export async function createRun(payload: CreateRunRequest): Promise<CreateRunResponse> {
  const res = await fetch(`${API_BASE}/runs`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json', ...accessCodeHeader() },
    body: JSON.stringify(payload),
  })
  if (!res.ok) {
    const err = await res.json().catch(() => ({ detail: 'Failed to create run' }))
    throw new Error(err.detail || `Request failed with status ${res.status}`)
  }
  return res.json()
}

export async function getRunState(threadId: string): Promise<RunStateResponse> {
  const res = await fetch(`${API_BASE}/runs/${threadId}/state`, { headers: accessCodeHeader() })
  if (!res.ok) {
    const err = await res.json().catch(() => ({ detail: 'Failed to retrieve state' }))
    throw new Error(err.detail || `Failed with status ${res.status}`)
  }
  return res.json()
}

export async function resumeRun(threadId: string, body: ResumeBody): Promise<ResumeRunResponse> {
  const res = await fetch(`${API_BASE}/runs/${threadId}/resume`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json', ...accessCodeHeader() },
    body: JSON.stringify(body),
  })
  if (!res.ok) {
    const err = await res.json().catch(() => ({ detail: 'Failed to resume run' }))
    throw new Error(err.detail || `Failed with status ${res.status}`)
  }
  return res.json()
}

export function subscribeToRunEvents(
  threadId: string,
  onEvent: (event: StreamEventPayload) => void,
  onClose?: () => void,
  onError?: (err: any) => void
): () => void {
  const url = `${API_BASE}/runs/${threadId}/stream`

  // EventSource cannot send custom headers, so we use fetch-event-source which
  // passes headers through the underlying fetch request. This also prevents the
  // access code from leaking into the URL (which Heroku router logs would capture).
  const eventTypes = [
    'status',
    'node_update',
    'hitl_paused',
    'completed',
    'rejected',
    'error',
    'done',
  ]

  const controller = new AbortController()

  fetchEventSource(url, {
    method: 'GET',
    headers: accessCodeHeader(),
    signal: controller.signal,
    onmessage: (ev) => {
      try {
        const data = JSON.parse(ev.data)
        const eventType: string = ev.event || data.event || data.type || 'message'
        if (eventTypes.includes(eventType as any)) {
          onEvent({
            event: eventType as StreamEventPayload['event'],
            data: data.data || data,
            timestamp: new Date().toLocaleTimeString(),
          })
          if (eventType === 'done' || eventType === 'error') {
            if (onClose) onClose()
            controller.abort()
          }
        } else {
          onEvent({
            event: 'message',
            data,
            timestamp: new Date().toLocaleTimeString(),
          })
        }
      } catch {
        onEvent({
          event: 'message',
          data: { raw: ev.data },
          timestamp: new Date().toLocaleTimeString(),
        })
      }
    },
    onerror: (err: any) => {
      if (onError) onError(err)
    },
    onclose: () => {
      if (onClose) onClose()
    },
  })

  // Return unsubscribe cleanup function
  return () => {
    controller.abort()
  }
}
