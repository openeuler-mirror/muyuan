import { pruneRPC } from './prune-rpc.mjs';

export default {
  id: 'contextpruner',
  setup(ctx) {
    return ctx.client.rpc(pruneRPC).events.on('status', ({ data, location }) => {
      // One client can receive events from several project locations.
      if (location?.directory && location.directory !== ctx.location.directory) return;
      const route = ctx.ui.router.current();
      if (route.type === 'session' && route.sessionID !== data.sessionID) return;
      ctx.ui.toast.show({
        title: 'ContextPruner',
        sessionID: data.sessionID,
        message: data.enabled ? '当前会话裁剪：已开启（ON）' : '当前会话裁剪：已关闭（OFF）',
        variant: data.enabled ? 'success' : 'info',
        duration: 5000,
      });
    });
  },
};
