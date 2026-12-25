/**
 * `bun run db:restore-point`: one dump of the database, made before a migration.
 * Exits non-zero, leaving no file, unless the dump is complete and readable.
 * README "Restore points" says how to restore one.
 */
import { mkdir, readdir, rename, rm } from 'node:fs/promises'
import { join } from 'node:path'

const KEEP = 10
const dir = process.env.RESTORE_POINT_DIR || '/var/lib/girke-restore-points'

if (!process.env.DATABASE_URL) throw new Error('DATABASE_URL is required')
const url = new URL(process.env.DATABASE_URL)
// In the environment, not in the arguments, where the password would be listed.
const env = {
  ...process.env,
  PGHOST: url.hostname,
  PGPORT: url.port || '5432',
  PGUSER: decodeURIComponent(url.username),
  PGPASSWORD: decodeURIComponent(url.password),
  PGDATABASE: decodeURIComponent(url.pathname.slice(1))
}

async function run(command: string[]) {
  const code = await Bun.spawn(command, { env, stdout: 'ignore', stderr: 'inherit' }).exited
  if (code !== 0) throw new Error(`${command[0]} exited with ${code}`)
}

const points = async (suffix: string) =>
  (await readdir(dir)).filter((name) => name.startsWith('restore-point-') && name.endsWith(suffix)).sort()

await mkdir(dir, { recursive: true, mode: 0o700 })
for (const name of await points('.partial')) await rm(join(dir, name))

const file = join(dir, `restore-point-${new Date().toISOString().replace(/[-:.]/g, '')}.dump`)
try {
  await run(['pg_dump', '--format=custom', `--file=${file}.partial`])
  await run(['pg_restore', '--list', `${file}.partial`])
  await rename(`${file}.partial`, file)
} catch (error) {
  await rm(`${file}.partial`, { force: true })
  throw error
}

for (const name of (await points('.dump')).slice(0, -KEEP)) await rm(join(dir, name))
console.log(`restore point: ${file}`)
