// Плагин DSH: при запуске приложения записывает его ссылку для входа в <папка DSH>/dsh-tg-link.txt.
// Ссылку выдаёт сама DSH через событие webserver/entry-url. Она действует только на этом ПК
// и только до закрытия приложения. Файл читает dsh_tg.py. Больше плагин ничего не делает.
import { rmSync, writeFileSync } from 'node:fs'
import { homedir } from 'node:os'
import { join } from 'node:path'

export const name = 'dsh-tg-link'
export const inject = ['webServer']

export function apply(ctx) {
  const file = join(process.env.DSH_HOME || join(homedir(), '.dsh'), 'dsh-tg-link.txt')
  let closed = false
  ctx.effect(() => () => {
    closed = true
    rmSync(file, { force: true })
  })
  const publish = () => {
    if (closed) return
    const entries = []
    ctx.emit(ctx.webServer, 'webserver/entry-url', ctx.webServer.getOrigin(), entries)
    const link = entries.map(entry => entry.url).find(url => url.includes('token='))
    if (link) writeFileSync(file, link + '\n', { mode: 0o600 })
    else console.error('dsh-tg-link: DSH не выдала ссылку для входа')
  }
  const ready = ctx.get('loader')?.await()
  if (ready) ready.then(publish, publish)
  else publish()
}
