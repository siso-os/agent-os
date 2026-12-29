// Pure zero-dependency deterministic POSIX ustar .tar.gz writer and fail-closed reader.
// Normalized mtime=0, uid=0, gid=0, sorted POSIX paths, and normalized gzip header bytes
// ensure byte-for-byte identical archives across macOS and Linux.
import { gunzipSync, gzipSync } from 'node:zlib';

const BLOCK_SIZE = 512;

export function assertSafeArchivePath(entryPath) {
  if (typeof entryPath !== 'string' || !entryPath) {
    throw new Error(`invalid archive path: empty`);
  }
  if (entryPath.includes('\0') || entryPath.includes('\\')) {
    throw new Error(`invalid archive path: ${entryPath}`);
  }
  if (entryPath.startsWith('/') || entryPath.endsWith('/')) {
    throw new Error(`invalid archive path: ${entryPath}`);
  }
  const parts = entryPath.split('/');
  for (const part of parts) {
    if (!part || part === '.' || part === '..') {
      throw new Error(`path traversal or empty segment in archive path: ${entryPath}`);
    }
  }
  return entryPath;
}

function splitUstarName(entryPath) {
  const bytes = Buffer.from(entryPath, 'utf8');
  if (bytes.length <= 100) {
    return { name: entryPath, prefix: '' };
  }
  const slash = entryPath.lastIndexOf('/');
  if (slash <= 0) {
    throw new Error(`archive path exceeds 100-byte ustar name limit: ${entryPath}`);
  }
  let idx = entryPath.length;
  while (idx > 0) {
    const pos = entryPath.lastIndexOf('/', idx - 1);
    if (pos <= 0) break;
    const prefix = entryPath.slice(0, pos);
    const name = entryPath.slice(pos + 1);
    if (Buffer.byteLength(prefix, 'utf8') <= 155 && Buffer.byteLength(name, 'utf8') <= 100) {
      return { name, prefix };
    }
    idx = pos;
  }
  throw new Error(`archive path cannot fit ustar prefix+name limits: ${entryPath}`);
}

function writeOctal(buf, offset, length, value) {
  const oct = Math.max(0, Math.floor(value)).toString(8);
  const digits = length - 1;
  if (oct.length > digits) {
    throw new Error(`octal field overflow: ${value} in ${length} bytes`);
  }
  buf.write(oct.padStart(digits, '0') + '\0', offset, length, 'ascii');
}

function buildHeader(entryPath, size, mode = 0o644) {
  assertSafeArchivePath(entryPath);
  const { name, prefix } = splitUstarName(entryPath);
  const header = Buffer.alloc(BLOCK_SIZE, 0);

  header.write(name, 0, 100, 'utf8');
  writeOctal(header, 100, 8, mode & 0o777);
  writeOctal(header, 108, 8, 0);
  writeOctal(header, 116, 8, 0);
  writeOctal(header, 124, 12, size);
  writeOctal(header, 136, 12, 0); // deterministic mtime=0
  header.fill(0x20, 148, 156); // checksum placeholder spaces
  header.write('0', 156, 1, 'ascii'); // regular file
  header.write('ustar\0', 257, 6, 'ascii');
  header.write('00', 263, 2, 'ascii');
  if (prefix) {
    header.write(prefix, 345, 155, 'utf8');
  }

  let checksum = 0;
  for (let i = 0; i < BLOCK_SIZE; i += 1) {
    checksum += header[i];
  }
  const chkStr = checksum.toString(8).padStart(6, '0');
  header.write(chkStr, 148, 6, 'ascii');
  header[154] = 0;
  header[155] = 0x20;
  return header;
}

/**
 * Create a deterministic .tar.gz Buffer from a Map<string, Buffer | { data: Buffer, mode?: number }>.
 */
export function createDeterministicTarGz(entries) {
  const sortedPaths = [...entries.keys()].sort((a, b) => (a < b ? -1 : a > b ? 1 : 0));
  const chunks = [];

  for (const entryPath of sortedPaths) {
    const raw = entries.get(entryPath);
    const data = Buffer.isBuffer(raw) ? raw : Buffer.from(raw.data);
    const mode = Buffer.isBuffer(raw) ? 0o644 : (raw.mode ?? 0o644);
    chunks.push(buildHeader(entryPath, data.length, mode));
    chunks.push(data);
    const remainder = data.length % BLOCK_SIZE;
    if (remainder !== 0) {
      chunks.push(Buffer.alloc(BLOCK_SIZE - remainder, 0));
    }
  }

  // Standard tar end-of-archive marker: two 512-byte zero blocks.
  chunks.push(Buffer.alloc(BLOCK_SIZE * 2, 0));
  const tarBuffer = Buffer.concat(chunks);
  const gz = gzipSync(tarBuffer, { level: 9 });
  // Normalize gzip header MTIME (bytes 4..7) and OS (byte 9 = 3 Unix) for cross-platform determinism.
  if (gz.length >= 10 && gz[0] === 0x1f && gz[1] === 0x8b) {
    gz[4] = 0;
    gz[5] = 0;
    gz[6] = 0;
    gz[7] = 0;
    gz[9] = 3;
  }
  return gz;
}

function readAsciiZ(buf, start, end) {
  const slice = buf.subarray(start, end);
  const nul = slice.indexOf(0);
  return slice.subarray(0, nul === -1 ? slice.length : nul).toString('utf8');
}

function parseOctal(buf, start, end) {
  const text = readAsciiZ(buf, start, end).trim();
  if (!text) return 0;
  if (!/^[0-7]+$/.test(text)) {
    throw new Error(`invalid octal tar header field: ${text}`);
  }
  return Number.parseInt(text, 8);
}

function verifyHeaderChecksum(header) {
  const stored = parseOctal(header, 148, 156);
  let computed = 0;
  for (let i = 0; i < BLOCK_SIZE; i += 1) {
    computed += i >= 148 && i < 156 ? 0x20 : header[i];
  }
  if (computed !== stored) {
    throw new Error(`tar header checksum mismatch (expected ${stored}, computed ${computed})`);
  }
}

function isZeroBlock(buf, offset) {
  for (let i = offset; i < offset + BLOCK_SIZE; i += 1) {
    if (buf[i] !== 0) return false;
  }
  return true;
}

/**
 * Fail-closed parser for .tar.gz archives.
 * Rejects corrupted headers, symlinks/hardlinks/devices, duplicate entries, and path traversal.
 * Returns Map<string, Buffer> of regular files.
 */
export function extractTarGzToMap(gzBuffer, { maxFiles = 2000, maxTotalBytes = 32 * 1024 * 1024 } = {}) {
  const tar = gunzipSync(gzBuffer);
  if (tar.length === 0 || tar.length % BLOCK_SIZE !== 0) {
    throw new Error(`corrupt tar stream length: ${tar.length}`);
  }

  const files = new Map();
  let offset = 0;
  let totalBytes = 0;

  while (offset + BLOCK_SIZE <= tar.length) {
    if (isZeroBlock(tar, offset)) {
      break;
    }
    const header = tar.subarray(offset, offset + BLOCK_SIZE);
    offset += BLOCK_SIZE;
    verifyHeaderChecksum(header);

    const name = readAsciiZ(header, 0, 100);
    const prefix = readAsciiZ(header, 345, 500);
    const fullName = prefix ? `${prefix}/${name}` : name;
    const typeFlag = String.fromCharCode(header[156]);
    const size = parseOctal(header, 124, 136);

    if (offset + size > tar.length) {
      throw new Error(`truncated tar entry: ${fullName}`);
    }

    if (typeFlag === '5') {
      // Directory entry: ensure path segments are safe and size is 0.
      const cleanDir = fullName.replace(/\/+$/, '');
      if (cleanDir && cleanDir !== '.') assertSafeArchivePath(cleanDir);
      if (size !== 0) throw new Error(`non-empty directory tar entry: ${fullName}`);
      continue;
    }

    if (typeFlag !== '0' && typeFlag !== '\0') {
      throw new Error(`forbidden non-regular tar entry type '${typeFlag}': ${fullName}`);
    }

    const cleanPath = assertSafeArchivePath(fullName);
    if (files.has(cleanPath)) {
      throw new Error(`duplicate archive entry: ${cleanPath}`);
    }
    if (files.size >= maxFiles) {
      throw new Error(`archive exceeds maximum file count (${maxFiles})`);
    }
    totalBytes += size;
    if (totalBytes > maxTotalBytes) {
      throw new Error(`archive exceeds maximum unpacked size (${maxTotalBytes} bytes)`);
    }

    const data = Buffer.from(tar.subarray(offset, offset + size));
    files.set(cleanPath, data);

    const padded = Math.ceil(size / BLOCK_SIZE) * BLOCK_SIZE;
    offset += padded;
  }

  return files;
}
