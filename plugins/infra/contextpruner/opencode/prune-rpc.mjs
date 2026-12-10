/** Native UI notifications only: no synthetic messages or model context. */
export const pruneRPC = {
  id: 'contextpruner',
  methods: {},
  events: {
    status: {
      schema: {
        type: 'object',
        properties: { sessionID: { type: 'string', minLength: 1 }, enabled: { type: 'boolean' } },
        required: ['sessionID', 'enabled'],
        additionalProperties: false,
      },
    },
  },
};
