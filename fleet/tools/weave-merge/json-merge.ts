export type JsonPrimitive = null | boolean | number | string;
export type JsonObject = { [key: string]: JsonValue };
export type JsonArray = JsonValue[];
export type JsonValue = JsonPrimitive | JsonObject | JsonArray;

export type ConflictReason =
  | 'both-modified'
  | 'both-added'
  | 'modify-delete'
  | 'type-mismatch'
  | 'array-conflict'
  | 'invalid-sorted-list'
  | 'invalid-keyed-array';

export interface JsonMergeConflict {
  pointer: string;
  reason: ConflictReason;
  base?: unknown;
  ours?: unknown;
  theirs?: unknown;
}

export interface MergeJsonOptions {
  /**
   * Named lists of sorted words to merge as 3-way sets (additions from either
   * side kept, deletions from either side applied, deduplicated and sorted).
   * Entries starting with `/` match an exact RFC 6901 JSON Pointer; bare names
   * match any object property with that key.
   */
  sortedLists?: readonly string[];
  /**
   * Optional arrays of objects keyed by one or more string fields, merged by
   * key identity rather than index. Keys may be RFC 6901 JSON Pointers or bare
   * property names; values name a single key field or a tuple of key fields.
   */
  keyedArrays?: Readonly<Record<string, string | readonly string[]>>;
  /**
   * When true, sort merged object keys lexicographically instead of keeping
   * base key order followed by ours-added and theirs-added keys.
   */
  sortKeys?: boolean;
}

export type JsonMergeResult =
  | { ok: true; value: unknown; conflicts: [] }
  | { ok: false; conflicts: JsonMergeConflict[] };

export function escapeJsonPointer(segment: string): string {
  return segment.replace(/~/g, '~0').replace(/\//g, '~1');
}

export function joinJsonPointer(base: string, segment: string | number): string {
  return `${base}/${escapeJsonPointer(String(segment))}`;
}

function cmpCodePoint(a: string, b: string): number {
  return a < b ? -1 : a > b ? 1 : 0;
}

function isPlainObject(value: unknown): value is Record<string, unknown> {
  return value !== null && typeof value === 'object' && !Array.isArray(value);
}

function valueKind(value: unknown): string {
  if (value === null) return 'null';
  if (Array.isArray(value)) return 'array';
  return typeof value;
}

function setProp(target: Record<string, unknown>, key: string, value: unknown): void {
  Object.defineProperty(target, key, {
    value,
    enumerable: true,
    writable: true,
    configurable: true,
  });
}

function cloneJson(value: unknown, sortKeys = false): unknown {
  if (Array.isArray(value)) return value.map(item => cloneJson(item, sortKeys));
  if (isPlainObject(value)) {
    const out: Record<string, unknown> = {};
    const keys = Object.keys(value);
    if (sortKeys) keys.sort(cmpCodePoint);
    for (const key of keys) setProp(out, key, cloneJson(value[key], sortKeys));
    return out;
  }
  return value;
}

function deepEqual(a: unknown, b: unknown, checkKeyOrder = false): boolean {
  if (a === b) return true;
  if (a === null || b === null || typeof a !== 'object' || typeof b !== 'object') return false;
  if (Array.isArray(a) || Array.isArray(b)) {
    if (!Array.isArray(a) || !Array.isArray(b) || a.length !== b.length) return false;
    for (let i = 0; i < a.length; i++) {
      if (!deepEqual(a[i], b[i], checkKeyOrder)) return false;
    }
    return true;
  }
  const ak = Object.keys(a as Record<string, unknown>);
  const bk = Object.keys(b as Record<string, unknown>);
  if (ak.length !== bk.length) return false;
  if (checkKeyOrder) {
    for (let i = 0; i < ak.length; i++) {
      if (ak[i] !== bk[i]) return false;
    }
  }
  const ao = a as Record<string, unknown>;
  const bo = b as Record<string, unknown>;
  for (const key of ak) {
    if (!Object.hasOwn(bo, key) || !deepEqual(ao[key], bo[key], checkKeyOrder)) return false;
  }
  return true;
}

function matchesSortedList(pointer: string, keyName: string | undefined, opts: MergeJsonOptions): boolean {
  const list = opts.sortedLists;
  if (!list || list.length === 0) return false;
  for (const rule of list) {
    if (rule.startsWith('/')) {
      if (rule === pointer) return true;
    } else if (keyName !== undefined && rule === keyName) {
      return true;
    }
  }
  return false;
}

function lookupKeyedArray(
  pointer: string,
  keyName: string | undefined,
  opts: MergeJsonOptions,
): readonly string[] | undefined {
  const map = opts.keyedArrays;
  if (!map) return undefined;
  let spec: string | readonly string[] | undefined;
  if (Object.hasOwn(map, pointer)) spec = map[pointer];
  else if (keyName !== undefined && !keyName.startsWith('/') && Object.hasOwn(map, keyName)) spec = map[keyName];
  if (spec === undefined) return undefined;
  const fields = typeof spec === 'string' ? [spec] : [...spec];
  return fields.length > 0 ? fields : undefined;
}

function mergeSortedStringList(
  base: unknown[],
  ours: unknown[],
  theirs: unknown[],
  pointer: string,
  conflicts: JsonMergeConflict[],
): string[] | undefined {
  const allStrings = (arr: unknown[]): arr is string[] => arr.every(item => typeof item === 'string');
  if (!allStrings(base) || !allStrings(ours) || !allStrings(theirs)) {
    conflicts.push({ pointer, reason: 'invalid-sorted-list', base, ours, theirs });
    return undefined;
  }
  const baseSet = new Set(base);
  const oursSet = new Set(ours);
  const theirsSet = new Set(theirs);
  const merged = new Set<string>();
  for (const item of baseSet) {
    if (oursSet.has(item) && theirsSet.has(item)) merged.add(item);
  }
  for (const item of oursSet) {
    if (!baseSet.has(item)) merged.add(item);
  }
  for (const item of theirsSet) {
    if (!baseSet.has(item)) merged.add(item);
  }
  return [...merged].sort(cmpCodePoint);
}

function indexKeyedArray(
  arr: unknown[],
  fields: readonly string[],
): Map<string, { item: Record<string, unknown>; index: number }> | null {
  const index = new Map<string, { item: Record<string, unknown>; index: number }>();
  for (let i = 0; i < arr.length; i++) {
    const item = arr[i];
    if (!isPlainObject(item)) return null;
    const parts: string[] = [];
    for (const field of fields) {
      if (!Object.hasOwn(item, field) || typeof item[field] !== 'string') return null;
      parts.push(item[field] as string);
    }
    const id = JSON.stringify(parts);
    if (index.has(id)) return null;
    index.set(id, { item, index: i });
  }
  return index;
}

function mergeKeyedArray(
  base: unknown[],
  ours: unknown[],
  theirs: unknown[],
  fields: readonly string[],
  pointer: string,
  opts: MergeJsonOptions,
  conflicts: JsonMergeConflict[],
): unknown[] | undefined {
  const baseIdx = indexKeyedArray(base, fields);
  const oursIdx = indexKeyedArray(ours, fields);
  const theirsIdx = indexKeyedArray(theirs, fields);
  if (!baseIdx || !oursIdx || !theirsIdx) {
    conflicts.push({ pointer, reason: 'invalid-keyed-array', base, ours, theirs });
    return undefined;
  }

  const out: unknown[] = [];
  const handled = new Set<string>();

  for (const [id, b] of baseIdx) {
    handled.add(id);
    const o = oursIdx.get(id);
    const t = theirsIdx.get(id);
    if (o && t) {
      out.push(mergeNode(b.item, o.item, t.item, joinJsonPointer(pointer, o.index), undefined, opts, conflicts));
    } else if (!o && !t) {
      continue;
    } else if (!o && t) {
      if (!deepEqual(b.item, t.item)) {
        conflicts.push({
          pointer: joinJsonPointer(pointer, t.index),
          reason: 'modify-delete',
          base: b.item,
          theirs: t.item,
        });
      }
    } else if (o && !t) {
      if (!deepEqual(b.item, o.item)) {
        conflicts.push({
          pointer: joinJsonPointer(pointer, o.index),
          reason: 'modify-delete',
          base: b.item,
          ours: o.item,
        });
      }
    }
  }

  for (const [id, o] of oursIdx) {
    if (handled.has(id)) continue;
    handled.add(id);
    const t = theirsIdx.get(id);
    if (t) {
      if (deepEqual(o.item, t.item)) {
        out.push(cloneJson(o.item, opts.sortKeys));
      } else {
        out.push(mergeObjects({}, o.item, t.item, joinJsonPointer(pointer, o.index), opts, conflicts));
      }
    } else {
      out.push(cloneJson(o.item, opts.sortKeys));
    }
  }

  for (const [id, t] of theirsIdx) {
    if (handled.has(id)) continue;
    out.push(cloneJson(t.item, opts.sortKeys));
  }

  return out;
}

function mergeObjects(
  base: Record<string, unknown>,
  ours: Record<string, unknown>,
  theirs: Record<string, unknown>,
  pointer: string,
  opts: MergeJsonOptions,
  conflicts: JsonMergeConflict[],
): Record<string, unknown> {
  const out: Record<string, unknown> = {};
  const handled = new Set<string>();

  for (const key of Object.keys(base)) {
    handled.add(key);
    const inOurs = Object.hasOwn(ours, key);
    const inTheirs = Object.hasOwn(theirs, key);
    const childPointer = joinJsonPointer(pointer, key);

    if (inOurs && inTheirs) {
      setProp(out, key, mergeNode(base[key], ours[key], theirs[key], childPointer, key, opts, conflicts));
    } else if (!inOurs && !inTheirs) {
      continue;
    } else if (!inOurs && inTheirs) {
      if (!deepEqual(base[key], theirs[key])) {
        conflicts.push({ pointer: childPointer, reason: 'modify-delete', base: base[key], theirs: theirs[key] });
      }
    } else if (inOurs && !inTheirs) {
      if (!deepEqual(base[key], ours[key])) {
        conflicts.push({ pointer: childPointer, reason: 'modify-delete', base: base[key], ours: ours[key] });
      }
    }
  }

  for (const key of Object.keys(ours)) {
    if (handled.has(key)) continue;
    handled.add(key);
    const childPointer = joinJsonPointer(pointer, key);
    if (Object.hasOwn(theirs, key)) {
      if (deepEqual(ours[key], theirs[key])) {
        setProp(out, key, cloneJson(ours[key], opts.sortKeys));
      } else if (isPlainObject(ours[key]) && isPlainObject(theirs[key])) {
        setProp(out, key, mergeObjects({}, ours[key], theirs[key], childPointer, opts, conflicts));
      } else if (Array.isArray(ours[key]) && Array.isArray(theirs[key]) && matchesSortedList(childPointer, key, opts)) {
        setProp(out, key, mergeSortedStringList([], ours[key], theirs[key], childPointer, conflicts));
      } else if (Array.isArray(ours[key]) && Array.isArray(theirs[key])) {
        const fields = lookupKeyedArray(childPointer, key, opts);
        if (fields) {
          setProp(out, key, mergeKeyedArray([], ours[key], theirs[key], fields, childPointer, opts, conflicts));
        } else {
          conflicts.push({ pointer: childPointer, reason: 'both-added', ours: ours[key], theirs: theirs[key] });
        }
      } else {
        conflicts.push({ pointer: childPointer, reason: 'both-added', ours: ours[key], theirs: theirs[key] });
      }
    } else {
      setProp(out, key, cloneJson(ours[key], opts.sortKeys));
    }
  }

  for (const key of Object.keys(theirs)) {
    if (handled.has(key)) continue;
    setProp(out, key, cloneJson(theirs[key], opts.sortKeys));
  }

  if (opts.sortKeys) {
    const sorted: Record<string, unknown> = {};
    for (const key of Object.keys(out).sort(cmpCodePoint)) setProp(sorted, key, out[key]);
    return sorted;
  }
  return out;
}

function mergeNode(
  base: unknown,
  ours: unknown,
  theirs: unknown,
  pointer: string,
  keyName: string | undefined,
  opts: MergeJsonOptions,
  conflicts: JsonMergeConflict[],
): unknown {
  if (deepEqual(ours, theirs, !opts.sortKeys)) return cloneJson(ours, opts.sortKeys);
  if (deepEqual(base, ours, !opts.sortKeys)) return cloneJson(theirs, opts.sortKeys);
  if (deepEqual(base, theirs, !opts.sortKeys)) return cloneJson(ours, opts.sortKeys);

  if (isPlainObject(base) && isPlainObject(ours) && isPlainObject(theirs)) {
    return mergeObjects(base, ours, theirs, pointer, opts, conflicts);
  }

  if (Array.isArray(base) && Array.isArray(ours) && Array.isArray(theirs)) {
    if (matchesSortedList(pointer, keyName, opts)) {
      return mergeSortedStringList(base, ours, theirs, pointer, conflicts);
    }
    const fields = lookupKeyedArray(pointer, keyName, opts);
    if (fields) {
      return mergeKeyedArray(base, ours, theirs, fields, pointer, opts, conflicts);
    }
    conflicts.push({ pointer, reason: 'array-conflict', base, ours, theirs });
    return undefined;
  }

  const baseKind = valueKind(base);
  const reason = baseKind === valueKind(ours) && baseKind === valueKind(theirs)
    ? 'both-modified'
    : 'type-mismatch';
  conflicts.push({ pointer, reason, base, ours, theirs });
  return undefined;
}

export function mergeJson3Way(
  base: unknown,
  ours: unknown,
  theirs: unknown,
  opts: MergeJsonOptions = {},
): JsonMergeResult {
  const conflicts: JsonMergeConflict[] = [];
  const value = mergeNode(base, ours, theirs, '', undefined, opts, conflicts);
  if (conflicts.length > 0) return { ok: false, conflicts };
  return { ok: true, value, conflicts: [] };
}
