/**
 * `bun run db:migrations-pending`: exits 0 when the database has every migration
 * in `drizzle/`, and 1 when one is still to run.
 */
import postgres from 'postgres'
import journal from '../drizzle/meta/_journal.json'

if (!process.env.DATABASE_URL) throw new Error('DATABASE_URL is required')
const sql = postgres(process.env.DATABASE_URL, { max: 1 })
const [table] = await sql`select to_regclass('drizzle.__drizzle_migrations')::text as name`
// The migrator applies what is newer than the newest it has recorded.
const [{ newest }] = table.name
  ? await sql`select max(created_at)::text as newest from drizzle.__drizzle_migrations`
  : [{ newest: null }]
await sql.end()

const pending = journal.entries.some((entry) => entry.when > Number(newest ?? 0))
console.log(pending ? 'migrations are pending' : 'nothing is pending')
process.exit(pending ? 1 : 0)
