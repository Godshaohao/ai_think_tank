import { Plugin } from '@opencode/plugin'
import { setupRuntime } from './runtime.mjs'
export default Plugin.define({id:'thinktank.runtime',async setup(ctx){return await setupRuntime(ctx)}})
