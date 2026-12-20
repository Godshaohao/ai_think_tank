// Plain ESM plugin entry matching verified OpenCode 2.5.0 hook-probe format.
import {setupTransportAdapter} from './adapter.mjs';

export default {
  id: 'thinktank.transport-adapter',
  async setup(ctx) {
    return await setupTransportAdapter(ctx);
  },
};
