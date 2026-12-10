#!/usr/bin/env node

/* global fetch */

const http = require('http')
const { decode, encode } = require('iconv-lite')

const port = process.env.PORT || 3000
const time = process.env.ARCHIVE_TIME || ''
const proxyName = 'timeprox'
const defaultUserAgent = `timeprox/${require('./package.json').version} (Node.js ${process.version}; https://github.com/remino/timeprox)`
const timeFallback = '19980614065737'

process.on('uncaughtException', e => {
	console.error(e)
})
process.on('unhandledRejection', e => {
	throw e
})

const pad = v => `${v.toString().length === 1 ? '0' : ''}${v}`

const formatOffset = date => {
	const offset = date.getTimezoneOffset()
	const p = offset < 0 ? '+' : '-'
	const h = pad(Math.floor(Math.abs(offset) / 60))
	const m = pad(Math.abs(offset) % 60)
	return `${p}${h}:${m}`
}

const formatDate = (date = new Date()) => {
	const y = date.getFullYear()
	const m = pad(date.getMonth() + 1)
	const d = pad(date.getDate())
	const h = pad(date.getHours())
	const n = pad(date.getMinutes())
	const s = pad(date.getSeconds())
	const z = `${formatOffset(date)}`
	return `${y}-${m}-${d}T${h}:${n}:${s}${z}`
}

const log = msg => {
	console.log(`[${formatDate()}] ${msg}`)
}

const arcUrl = url => {
	const { pathname } = new URL(url)
	return /^\/web\/\d+((fw|im)_)?\//.test(pathname)
		? `https://web.archive.org${pathname}`
		: `https://web.archive.org/web/${time}${timeFallback.slice(time.length)}/${url}`
}

const filterBody = body =>
	body
		.replace(/https:\/\/web\.archive\.org\//gi, 'http://web.archive.org/')
		.replace(/(https?:\/\/web\.archive\.org)?\/web\/\d+(\/|fw_\/)/g, '')
		.replace(/^[\s\t\r\n]+</i, '<')
		.replace(
			/(<head[^>]*>)(.|[\r\n])*<!-- End Wayback Rewrite JS Include -->/i,
			'$1'
		)
		.replace(
			/(<html[^>]*>)(.|[\r\n])*<!-- End Wayback Rewrite JS Include -->/i,
			'$1'
		)

const isStartOf = (substr, str) =>
	`${str || ''}`.slice(0, substr.length) === substr

const isFetchResText = fetchRes => {
	const contentType = fetchRes.headers.get('content-type')
	return !!['text/html', 'text/plain'].find(type =>
		isStartOf(type, contentType)
	)
}

const isFetchResTs404 = fetchRes => fetchRes.headers.get('x-ts') === '404'

const setContentType = (fetchRes, res) => {
	const { headers } = fetchRes
	const contentType = headers.get('content-type')

	if (contentType) {
		res.setHeader('content-type', contentType)
		return
	}

	const guessedContentType = headers.get('x-archive-guessed-content-type')
	const guessedCharset = headers.get('x-archive-guessed-charset')
	if (guessedContentType) {
		const mimeCharset = guessedCharset ? `; charset=${guessedCharset}` : ''
		res.setHeader('content-type', `${guessedContentType}${mimeCharset}`)
	}
}

const setHeaders = (fetchRes, req, res) => {
	const hopByHopHeaders = [
		'connection',
		'content-encoding',
		'content-length',
		'keep-alive',
		'link',
		'proxy-authenticate',
		'proxy-authorization',
		'te',
		'trailers',
		'transfer-encoding',
		'upgrade',
	]
	const connectionHeader = fetchRes.headers.get('connection') || ''
	const connectionHeaders = connectionHeader.split(',')
		.map(name => name.trim().toLowerCase())

	fetchRes.headers.forEach((value, name) => {
		const responseName = name.replace(/^x-archive-orig-/, '')
		if (hopByHopHeaders.includes(name) || hopByHopHeaders.includes(responseName)) return
		if (connectionHeaders.includes(name) || connectionHeaders.includes(responseName)) return
		if (/^x-archive-(?!orig)/.test(name)) return
		res.setHeader(responseName, value)
	})

	res.statusCode = fetchRes.status
	res.setHeader(`x-${proxyName}-archive-url`, fetchRes.url)
	res.setHeader(`x-${proxyName}-request-time`, formatDate())
	res.setHeader(`x-${proxyName}-request-url`, req.url)
	setContentType(fetchRes, res)
}

const sendBody = async (fetchRes, res) => {
	const body = Buffer.from(await fetchRes.arrayBuffer())

	if (!isFetchResText(fetchRes)) {
		res.end(body)
		return
	}

	const bodyCharset =
		fetchRes.headers.get('x-archive-guessed-charset') || 'utf8'
	// Need to rewrite this to use decodeStream instead but we need to know the
	// charset from the response. Chicken and egg.
	// https://github.com/pillarjs/iconv-lite/wiki/Use-Buffers-when-decoding
	const src = decode(body, bodyCharset)
	const filtered = filterBody(src)
	const resBody = encode(filtered, 'utf8')
	res.end(resBody, 'utf8')
}

const notFound = (res, url) => {
	console.error('Not Found', url)
	return res.writeHead(404).end(`${proxyName}: Not Found`)
}

const serverError = (res, e) => {
	console.error(e)
	if (res.headersSent) return res.destroy()
	return res.writeHead(502).end(`${proxyName}: Bad Gateway`)
}

const server = http.createServer((req, res) => {
	const userAgent = req.headers['user-agent'] || defaultUserAgent
	fetch(arcUrl(req.url), { headers: { 'user-agent': userAgent } })
		.then(fetchRes => {
			log(`${req.url} => ${fetchRes.url}`)
			if (isFetchResTs404(fetchRes)) return notFound(res, fetchRes.url)
			setHeaders(fetchRes, req, res)
			return sendBody(fetchRes, res)
		})
		.catch(e => serverError(res, e))
})

log(`HTTP Proxy: http://localhost:${port}`)
server.listen(port)
