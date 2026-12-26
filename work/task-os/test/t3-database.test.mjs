import test from 'node:test'
import assert from 'node:assert/strict'
import fs from 'node:fs'
import os from 'node:os'
import path from 'node:path'
import { t3Database } from '../src/house.mjs'

test('the T3 database is the newest shape in the folder, and its helpers are not databases', () => {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 't3-database-'))
  const pick = (...names) => { for (const name of names) fs.writeFileSync(path.join(dir, name), ''); return path.basename(t3Database(dir)) }
  try {
    assert.equal(pick(), 'state.sqlite')
    assert.equal(pick('state.sqlite', 'state.sqlite-wal', 'mystatev99.sqlite'), 'state.sqlite')
    assert.equal(pick('statev9.sqlite', 'statev10.sqlite', 'statev11.sqlite-wal'), 'statev10.sqlite')
    assert.equal(path.basename(t3Database(path.join(dir, 'gone'))), 'state.sqlite')
  } finally { fs.rmSync(dir, { recursive: true, force: true }) }
})
