// Cloudflare Worker: tigerlane webhook -> GitHub Actions repository_dispatch.
//
// tigerlane webhooks can only POST a signed JSON body (X-Hub-Signature-256) — they
// can't add an Authorization header, so they can't POST directly to GitHub's
// /dispatches endpoint. This Worker sits in between: it verifies the tigerlane
// signature, then re-issues the event as a repository_dispatch call carrying a
// GitHub PAT.
//
// Env bindings (set with `wrangler secret put <NAME>`):
//   TIGERLANE_WEBHOOK_SECRET  the secret configured on the tigerlane webhook
//   GITHUB_TOKEN              fine-grained PAT with Contents: Read/Write + Actions: RW
//   GITHUB_REPO               "tigerlab/tsdautomator" (or wherever the workflow lives)
//   GITHUB_EVENT_TYPE         optional; defaults to "tigerlane-ticket-created"
//   ONLY_ON_CREATE            optional; "1" (default) forwards only card.created

export default {
    async fetch(request, env) {
        if (request.method !== 'POST') {
            return new Response('POST only', { status: 405 });
        }

        const bodyText = await request.text();
        const signature = request.headers.get('X-Hub-Signature-256') || '';
        const expected = await sign(env.TIGERLANE_WEBHOOK_SECRET || '', bodyText);
        if (!env.TIGERLANE_WEBHOOK_SECRET || !timingSafeEqual(signature, expected)) {
            return new Response('Invalid signature', { status: 401 });
        }

        let payload;
        try {
            payload = JSON.parse(bodyText);
        } catch {
            return new Response('Malformed JSON', { status: 400 });
        }

        // By default only forward brand-new tickets — a comment or a move on an existing
        // card must not re-fire /ticket-detective. Flip ONLY_ON_CREATE=0 to relay every event.
        const onlyCreate = (env.ONLY_ON_CREATE ?? '1') !== '0';
        if (onlyCreate && payload.event !== 'card.created') {
            return new Response(`ignoring ${payload.event}`, { status: 200 });
        }

        const eventType = env.GITHUB_EVENT_TYPE || 'tigerlane-ticket-created';
        const dispatchBody = {
            event_type: eventType,
            client_payload: {
                cardId: payload.card?.id,
                cardKey: payload.card?.key,
                cardUrl: payload.card?.url,
                boardShortCode: payload.board?.short_code,
                boardName: payload.board?.name,
                sourceEvent: payload.event,
            },
        };

        const gh = await fetch(`https://api.github.com/repos/${env.GITHUB_REPO}/dispatches`, {
            method: 'POST',
            headers: {
                Authorization: `Bearer ${env.GITHUB_TOKEN}`,
                Accept: 'application/vnd.github+json',
                'Content-Type': 'application/json',
                'User-Agent': 'tigerlane-relay',
            },
            body: JSON.stringify(dispatchBody),
        });

        if (!gh.ok) {
            const detail = await gh.text();
            return new Response(`GitHub dispatch failed: ${gh.status} ${detail}`, { status: 502 });
        }
        return new Response(`dispatched ${eventType} for ${payload.card?.key}`, { status: 202 });
    },
};

async function sign(secret, body) {
    const key = await crypto.subtle.importKey(
        'raw',
        new TextEncoder().encode(secret),
        { name: 'HMAC', hash: 'SHA-256' },
        false,
        ['sign'],
    );
    const mac = await crypto.subtle.sign('HMAC', key, new TextEncoder().encode(body));
    return (
        'sha256=' +
        [...new Uint8Array(mac)].map((b) => b.toString(16).padStart(2, '0')).join('')
    );
}

function timingSafeEqual(a, b) {
    if (a.length !== b.length) return false;
    let r = 0;
    for (let i = 0; i < a.length; i++) r |= a.charCodeAt(i) ^ b.charCodeAt(i);
    return r === 0;
}
