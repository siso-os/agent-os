// Start the long CLI suites first. Every discovered file belongs to exactly one CI shard.
import { spawn } from 'node:child_process'
import { readdirSync } from 'node:fs'
import { availableParallelism } from 'node:os'
import { join } from 'node:path'
import { parseArgs } from 'node:util'

const { values: { shard } } = parseArgs({ options: { shard: { type: 'string' } } })
if (shard !== undefined && !/^[1-4]$/.test(shard)) throw new Error('Expected --shard 1 through 4')
const long = ['eval-cli-mutants', 'forge-cli-mutants', 'eval-harness', 'install',
  'oracle-membrane-guard', 'rest-adopt-run', 'forge-mcp-mutants', 'siso-forge']
  .map(name => `test/${name}.test.ts`)
const files = ['test', 'ops/graft/trace-lock'].flatMap(dir => {
  const found = readdirSync(dir).filter(name => name.endsWith('.test.ts')).sort()
  if (!found.length) throw new Error(`Missing suites in ${dir}`)
  return found.map(name => join(dir, name))
})
const ordered = [...long.filter(file => files.includes(file)), ...files.filter(file => !long.includes(file))]
const selected = ordered.filter((_, i) => !shard || i % 4 === Number(shard) - 1)
if (!selected.length) throw new Error('Empty test shard')

function run(program, ...args) {
  return new Promise((resolve, reject) => {
    const child = spawn(program, args, { stdio: 'inherit' })
    child.on('error', reject)
    child.on('close', code => resolve(code === 0))
  })
}

const workers = Math.min(shard ? 4 : 8, availableParallelism())
const checks = [run(process.execPath, '--test', `--test-concurrency=${workers}`, ...selected)]
if (!shard || shard === '1') checks.push(run('npm', 'run', 'check'))
if (!shard || shard === '2') checks.push(run('npm', 'run', 'spells:verify'))
if (!shard || shard === '3') checks.push(run('python3', '-B', '-m', 'unittest', 'discover', '-s', 'test', '-p', 'test_*.py', '-v'))
if (!(await Promise.all(checks)).every(Boolean)) process.exitCode = 1
