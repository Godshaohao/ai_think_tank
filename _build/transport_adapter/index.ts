// @opencode/plugin TS entry for hosts requiring index.ts.
import {Plugin} from '@opencode/plugin';
import {setupTransportAdapter} from './adapter.mjs';

export default Plugin.define({
  id: 'thinktank.transport-adapter',
  async setup(ctx) {
    return await setupTransportAdapter(ctx);
  },
});
