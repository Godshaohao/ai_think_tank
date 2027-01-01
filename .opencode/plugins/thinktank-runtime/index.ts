import { Plugin } from '@opencode/plugin'
import { setupRuntime } from './runtime.mjs'
import { setupThinkTankTui } from './tui.mjs'

export default Plugin.define({
  id: 'thinktank.runtime',
  async setup(ctx) {
    const runtimeCleanup = await setupRuntime(ctx)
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
