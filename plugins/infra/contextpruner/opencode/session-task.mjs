/** One task source per native session; tool calls capture an immutable text value. */
export class SessionTasks {
  constructor() {
    this.tasks = new Map();
  }
  observe(event) {
    if (typeof event.sessionID !== 'string' || !Array.isArray(event.messages)) return;
    for (const message of [...event.messages].reverse()) {
      // Native context messages carry the original message ID. Generated summaries
      // without an originating user message must not replace the remembered task.
      if (message.role !== 'user' || typeof message.id !== 'string' || !message.id) continue;
      const text = (
        typeof message.content === 'string'
          ? message.content
          : Array.isArray(message.content)
            ? message.content
                .filter((part) => part.type === 'text')
                .map((part) => part.text ?? '')
                .join('\n')
            : ''
      ).trim();
      this.tasks.set(event.sessionID, text);
      return;
    }
  }
  get(sessionID) {
    return this.tasks.get(sessionID) ?? '';
  }
  delete(sessionID) {
    this.tasks.delete(sessionID);
  }
  clear() {
    this.tasks.clear();
  }
}
