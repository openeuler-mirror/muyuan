/** Read one bounded JSON message per connection; trailing frames are not consumed.
 * Callers must not reuse the stream for another message. UTF-8 is decoded once. */
export async function readJsonMessage(
  stream,
  { maxBytes = 4 * 1024 * 1024, newline = false } = {},
) {
  const chunks = [];
  let bytes = 0;
  const decode = () =>
    JSON.parse(new TextDecoder('utf-8', { fatal: true }).decode(Buffer.concat(chunks)));
  for await (const chunk of stream.iterator({ destroyOnReturn: false })) {
    const buffer = Buffer.isBuffer(chunk) ? chunk : Buffer.from(chunk);
    const end = newline ? buffer.indexOf(10) : -1;
    const part = end < 0 ? buffer : buffer.subarray(0, end);
    bytes += part.length;
    if (bytes > maxBytes) throw new Error('JSON message exceeds byte limit');
    chunks.push(part);
    if (end >= 0) return decode();
  }
  return decode();
}
