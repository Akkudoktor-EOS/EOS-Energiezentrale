/**
 * The menu of Home Assistant around the panel. While Home Assistant hides its sidebar (phone,
 * narrow window or user setting), every page has to offer the button that opens it. Only panel.js
 * sees that state; it tells the iframe and opens the menu on request.
 */
import { shallowRef, type ShallowRef } from 'vue'
import type { BridgeWindow } from '@/utils/bridge'

const CHANNEL = 'eos-energy-menu'

export interface HomeAssistantMenu {
  /** Home Assistant hides its sidebar: the panel shows the menu button. */
  readonly visible: ShallowRef<boolean>
  /** Ask for the current state; panel.js reports later changes by itself. */
  start(): void
  toggle(): void
}

export function createHomeAssistantMenu(view: BridgeWindow): HomeAssistantMenu {
  const visible = shallowRef(false)
  const send = (action: 'state' | 'toggle') => {
    if ((view.parent as unknown) !== (view as unknown)) view.parent.postMessage({ channel: CHANNEL, action }, view.location.origin)
  }
  view.addEventListener('message', event => {
    const data = event.data as { channel?: unknown; visible?: unknown } | null
    if (event.source !== view.parent || event.origin !== view.location.origin || data?.channel !== CHANNEL) return
    visible.value = data.visible === true
  })
  return { visible, start: () => send('state'), toggle: () => send('toggle') }
}
