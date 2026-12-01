import type { WsConnectionStatus, WsServerMessage } from '../types/waa'

export interface WsClientCallbacks {
  onStatus: (status: WsConnectionStatus) => void
  onMessage: (msg: WsServerMessage) => void
}

export class WaaWsClient {
  private ws: WebSocket | null = null
  private callbacks: WsClientCallbacks
  private reconnectTimer: number | null = null
  private attempt = 0
  private closedManually = false

  constructor(callbacks: WsClientCallbacks) {
    this.callbacks = callbacks
  }

  private buildUrl(): string {
    const proto = window.location.protocol === 'https:' ? 'wss:' : 'ws:'
    return `${proto}//${window.location.host}/ws`
  }

  connect(): void {
    this.closedManually = false
    this.clearReconnect()
    this.openSocket()
  }

  disconnect(): void {
    this.closedManually = true
    this.clearReconnect()
    if (this.ws) {
      try {
        this.ws.close()
      } catch {
        // ignore
      }
      this.ws = null
    }
    this.callbacks.onStatus('closed')
  }

  private clearReconnect(): void {
    if (this.reconnectTimer !== null) {
      window.clearTimeout(this.reconnectTimer)
      this.reconnectTimer = null
    }
  }

  private scheduleReconnect(): void {
    if (this.closedManually) return
    this.clearReconnect()
    const delay = Math.min(5000, 600 * Math.pow(1.6, this.attempt))
    this.attempt += 1
    this.reconnectTimer = window.setTimeout(() => {
      this.openSocket()
    }, delay)
  }

  private openSocket(): void {
    if (this.ws) {
      try {
        this.ws.onopen = null
        this.ws.onmessage = null
        this.ws.onclose = null
        this.ws.onerror = null
        this.ws.close()
      } catch {
        // ignore
      }
      this.ws = null
    }

    this.callbacks.onStatus('connecting')
    let socket: WebSocket
    try {
      socket = new WebSocket(this.buildUrl())
    } catch {
      this.callbacks.onStatus('closed')
      this.scheduleReconnect()
      return
    }
    this.ws = socket

    socket.onopen = () => {
      this.attempt = 0
      this.callbacks.onStatus('open')
    }

    socket.onmessage = (ev) => {
      try {
        const parsed = JSON.parse(String(ev.data)) as WsServerMessage
        if (parsed && (parsed.type === 'state' || parsed.type === 'event')) {
          this.callbacks.onMessage(parsed)
        }
      } catch {
        // ignore malformed packets
      }
    }

    socket.onerror = () => {
      // onclose will handle reconnect
    }

    socket.onclose = () => {
      this.callbacks.onStatus('closed')
      this.scheduleReconnect()
    }
  }
}
