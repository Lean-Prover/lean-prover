// The native Prover input table is inserted here at sync time.
export const symbols: Readonly<Record<string, string>> = Object.freeze(/* table */ {});

export interface Expansion {
  start: number;
  end: number;
  text: string;
}

// Browser offsets count UTF-16 code units, including surrogate pairs. Keep
// ranges in these units until conversion to a 1-based Lean cursor position.
export function expansion(
  value: string,
  start: number,
  end = start,
): Expansion | undefined {
  if (start !== end || start > value.length || start < 2) return;
  const from = Math.max(0, start - 18);
  for (let slash = start - 2; slash >= from; slash--) {
    if (value[slash] !== "\\") continue;
    if (slash > 0 && value[slash - 1] === "\\") return;
    const key = value.slice(slash + 1, start);
    if (Object.hasOwn(symbols, key)) {
      return { start: slash, end: start, text: symbols[key] };
    }
    return;
  }
}

export function cursorPosition(value: string, offset: number) {
  const end = Math.min(value.length, Math.max(0, offset));
  let line = 1;
  let start = 0;
  for (;;) {
    const newline = value.indexOf("\n", start);
    if (newline === -1 || newline >= end) break;
    line++;
    start = newline + 1;
  }
  return { line, column: 1 + Array.from(value.slice(start, end)).length };
}

export function bindLeanInput(
  field: HTMLInputElement | HTMLTextAreaElement,
) {
  field.addEventListener("keydown", (event: Event) => {
    const key = event as KeyboardEvent;
    if (
      key.key !== "Tab" || key.shiftKey || key.altKey || key.ctrlKey ||
      key.metaKey || key.isComposing || field.readOnly || field.disabled
    ) return;
    const action = expansion(
      field.value, field.selectionStart ?? 0, field.selectionEnd ?? 0,
    );
    if (!action) return;
    event.preventDefault();
    field.setRangeText(action.text, action.start, action.end, "end");
    field.dispatchEvent(new Event("input", { bubbles: true }));
  });
}
