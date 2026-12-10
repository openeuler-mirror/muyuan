export const PURPOSE_REVISION = 'contextpruner-purpose-v1';
export const PURPOSE_PARAMETER =
  'Required on every call. In one concise sentence, state what this call needs to establish or retrieve for the current task. For source reads, describe the behavior, conditions, dependencies, or question being checked. For other operations, state their actual purpose. Base it on this call; do not merely repeat the command or mechanically reuse an earlier purpose.';
export const PURPOSE_SCHEMA = Object.freeze({
  type: 'string',
  minLength: 1,
  pattern: '\\S',
  description: PURPOSE_PARAMETER,
});

export function splitPurpose(input) {
  if (
    !input ||
    typeof input !== 'object' ||
    Array.isArray(input) ||
    typeof input.purpose !== 'string' ||
    !input.purpose.trim()
  )
    throw new TypeError(
      'purpose is required: state what this call needs to establish or retrieve.',
    );
  if (['view', 'question', 'guidance'].some((key) => Object.hasOwn(input, key)))
    throw new TypeError(
      'Use purpose; view, question, and guidance are not parameters of this tool.',
    );
  const { purpose, ...nativeArgs } = input;
  return { purpose, nativeArgs };
}

// The schema field carries PURPOSE_PARAMETER, so the system rule keeps only
// what the field does not say, and tool descriptions are left native (no second copy).
export const PURPOSE_INSTRUCTIONS = `Every read and shell call requires a nonempty purpose, as described by its purpose parameter.
Initial exploration allows a broad purpose related to the task.
For source reads, express what needs to be verified without assuming a suspected defect is established.
When recovering a previously omitted range or comparing complete original evidence, state that need and what you are checking.
Issue independent tool calls together in the same turn when appropriate; give each its own purpose. Continue following these rules after context compaction.`;

export function purposePrompts(revision = PURPOSE_REVISION) {
  if (revision !== PURPOSE_REVISION) throw new Error('Unsupported purpose revision: ' + revision);
  return Object.freeze({ revision, instructions: PURPOSE_INSTRUCTIONS });
}
