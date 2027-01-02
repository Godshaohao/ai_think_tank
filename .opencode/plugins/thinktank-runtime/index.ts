import { Plugin } from '@opencode/plugin'
import { setupRuntime } from './runtime.mjs'
import { setupThinkTankTui } from './tui.mjs'

export default Plugin.define({
  id: 'thinktank.runtime',
  async setup(ctx) {
    let runtimeCleanup
    try {
      runtimeCleanup = await setupRuntime(ctx)
    } catch (err) {
      const msg = err instanceof Error ? err.message : String(err)
      console.error(`[THINKTANK FATAL] thinktank.runtime failed to load and is NOT active: ${msg}`)
      console.error('[THINKTANK FATAL] Fix the reported prerequisite (e.g. chmod 700 "$TT_STATE_HOME") and restart OpenCode; do NOT treat this session as guarded.')
      throw err
    }
    let tuiCtrl = null
    try {
      if (ctx?.tui && (typeof ctx.tui.registerPanel === 'function' || typeof ctx.tui.registerCommand === 'function')) {
        tuiCtrl = await setupThinkTankTui(ctx)
      }
    } catch {
      tuiCtrl = null
    }
    const disposeAll = async () => {
      if (tuiCtrl?.dispose) {
        try { await tuiCtrl.dispose() } catch {}
      }
      if (typeof runtimeCleanup === 'function') {
        await runtimeCleanup()
      }
    }
    if (runtimeCleanup?.transportDiagnostics) {
      disposeAll.transportDiagnostics = runtimeCleanup.transportDiagnostics
    }
    disposeAll.tuiStatus = () => tuiCtrl
      ? { embedded: tuiCtrl.embedded, refreshMode: tuiCtrl.refreshMode, fallbackReason: tuiCtrl.fallbackReason, readOnly: true }
      : { embedded: false, refreshMode: 'CHAT_SNAPSHOT', fallbackReason: 'host_lacks_tui_slot', readOnly: true }
    return disposeAll
  },
})
