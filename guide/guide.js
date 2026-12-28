'use strict'

const nav = document.querySelector('nav')
const links = [...nav.querySelectorAll('ol a')]
const sections = links.map(link => document.getElementById(link.hash.slice(1)))
const printButton = document.getElementById('print')
printButton.hidden = false
printButton.addEventListener('click', () => window.print())
if (location.protocol === 'http:' || location.protocol === 'https:') {
  document.querySelectorAll('.site-link').forEach(link => { link.hidden = false })
}

let queued = false
let active = -1
function syncIndex () {
  queued = false
  const top = getComputedStyle(nav.parentElement).display === 'block' ? nav.offsetHeight + 48 : 104
  const current = window.innerHeight + window.scrollY >= document.documentElement.scrollHeight - 3
    ? links.length - 1 : Math.max(0, sections.filter(s => s.getBoundingClientRect().top <= top).length - 1)
  if (active === current) return
  active = current
  links.forEach((link, index) => {
    if (index === current) link.setAttribute('aria-current', 'location')
    else link.removeAttribute('aria-current')
  })
  const list = nav.querySelector('ol')
  const link = links[current]
  const pos = link.getBoundingClientRect()
  const frame = list.getBoundingClientRect()
  if (pos.left < frame.left || pos.right > frame.right) list.scrollLeft += pos.left - frame.left - 10
  if (pos.top < frame.top || pos.bottom > frame.bottom) list.scrollTop += pos.top - frame.top - 8
}
function queueUpdate () {
  if (queued) return
  queued = true
  window.requestAnimationFrame(syncIndex)
}
window.addEventListener('scroll', queueUpdate, { passive: true })
window.addEventListener('resize', queueUpdate)
window.addEventListener('load', queueUpdate)
syncIndex()

// Preserve the original images when scripting is off and when printing.
if ('HTMLDialogElement' in window) {
  const viewer = document.createElement('dialog')
  viewer.className = 'viewer'
  viewer.setAttribute('aria-label', '查看原图')
  const close = document.createElement('button')
  close.type = 'button'
  close.textContent = '关闭'
  close.addEventListener('click', () => viewer.close())
  const frame = document.createElement('div')
  frame.tabIndex = 0
  const image = new Image()
  frame.append(image)
  viewer.append(close, frame)
  viewer.addEventListener('click', event => {
    if (event.target === viewer) viewer.close()
  })
  document.querySelectorAll('figure img').forEach(thumb => {
    const button = document.createElement('button')
    button.type = 'button'
    button.className = 'zoom'
    button.setAttribute('aria-label', '放大截图，' + thumb.alt)
    button.title = '查看原图'
    button.addEventListener('click', () => {
      image.src = thumb.src
      image.alt = thumb.alt
      if (!viewer.isConnected) document.body.append(viewer)
      viewer.showModal()
      frame.scrollTo(0, 0)
    })
    thumb.replaceWith(button)
    button.append(thumb)
  })
}
