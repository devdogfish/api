import { afterEach, beforeEach, expect, test } from 'bun:test'
import { chmod, mkdir, mkdtemp, readdir, readFile, rm, writeFile } from 'node:fs/promises'
import { tmpdir } from 'node:os'
import { join } from 'node:path'

// The command runs as Ops runs it, with stand-ins for the two Postgres tools.
let root = ''
let points = ''

async function tool(name: string, body: string) {
  await writeFile(join(root, 'bin', name), `#!/bin/sh\n${body}\n`)
  await chmod(join(root, 'bin', name), 0o755)
}

async function restorePoint(env: Record<string, string> = {}) {
  const child = Bun.spawn([process.execPath, 'run', 'scripts/restore-point.ts'], {
    env: {
      PATH: `${join(root, 'bin')}:${process.env.PATH}`,
      RESTORE_POINT_DIR: points,
      DATABASE_URL: 'postgres://made_up:not%40real@db.invalid:5433/made_up_db',
      ...env
    },
    stdout: 'pipe',
    stderr: 'pipe'
  })
  const [out, err, code] = await Promise.all([new Response(child.stdout).text(), new Response(child.stderr).text(), child.exited])
  return { output: out + err, code }
}

// Writes the file named after --file=, and notes how it was reached.
const dumps = `for a in "$@"; do case "$a" in --file=*) f=\${a#--file=} ;; esac; done
echo "$PGHOST $PGPORT $PGUSER $PGPASSWORD $PGDATABASE" > "$f"`

beforeEach(async () => {
  root = await mkdtemp(join(tmpdir(), 'restore-point-'))
  points = join(root, 'points')
  await mkdir(join(root, 'bin'))
  await tool('pg_dump', dumps)
  await tool('pg_restore', 'exit 0')
})

afterEach(() => rm(root, { recursive: true, force: true }))

test('makes one dump of the database in DATABASE_URL, without printing its password', async () => {
  const { code, output } = await restorePoint()
  const files = await readdir(points)

  expect(code).toBe(0)
  expect(files).toEqual([expect.stringMatching(/^restore-point-\d{8}T\d{9}Z\.dump$/)])
  expect(await readFile(join(points, files[0]), 'utf8')).toBe('db.invalid 5433 made_up not@real made_up_db\n')
  expect(output).toContain(files[0])
  expect(output).not.toContain('not@real')
  expect(output).not.toContain('not%40real')
})

test.each([
  ['pg_dump fails half way', 'pg_dump', `${dumps}\nsleep 0.2\nexit 1`],
  ['the dump cannot be read back', 'pg_restore', 'exit 1']
])('fails and leaves no file when %s', async (_, name, body) => {
  await tool(name, body)

  expect((await restorePoint()).code).not.toBe(0)
  expect(await readdir(points)).toEqual([])
})

test('fails without DATABASE_URL', async () => {
  expect((await restorePoint({ DATABASE_URL: '' })).code).not.toBe(0)
})

test('keeps the ten newest restore points and nothing half written', async () => {
  await mkdir(points)
  const old = Array.from({ length: 11 }, (_, i) => `restore-point-200001${String(i + 1).padStart(2, '0')}T000000000Z.dump`)
  for (const name of [...old, 'restore-point-20000101T000000000Z.dump.partial']) await writeFile(join(points, name), '')

  expect((await restorePoint()).code).toBe(0)
  const files = (await readdir(points)).sort()

  expect(files).toHaveLength(10)
  expect(files.slice(0, 9)).toEqual(old.slice(2))
  expect(files[9].endsWith('.dump')).toBe(true)
})
