export type CircleSpan = {
  type: "bold" | "italic" | "custom_emoji";
  offset: number;
  length: number;
  custom_emoji_id?: string;
};
export type CircleEmoji = { role: string; id: string; fallback: string };
export type CircleRichValue = { text: string; spans: CircleSpan[] };

export function normalizeCircleSpans(value: string, spans: CircleSpan[]) {
  const leading = value.length - value.trimStart().length;
  const trailing = value.trimEnd().length;
  return [...spans].sort((a, b) => a.offset - b.offset).flatMap(span => {
    const start = Math.max(leading, span.offset);
    const end = Math.min(trailing, span.offset + span.length);
    return end > start ? [{ ...span, offset: start - leading, length: end - start }] : [];
  });
}
