import { h } from "../core.js";

const TOKENS = /```([\s\S]+?)```|`([^`\n]+)`|\*\*(\S(?:[^*]*\S)?)\*\*|~~(\S(?:[^~]*\S)?)~~|\|\|(\S(?:[^|]*\S)?)\|\||(?<![\w*])\*(\S(?:[^*\n]*\S)?)\*(?![\w*])|(https?:\/\/[^\s<>"]+)|(?<![\w@])@([A-Za-z0-9_.-]{1,150})/g;

/** Punctuation after a link belongs to the sentence, except a closing bracket opened inside it. */
function splitLink(raw) {
    let end = raw.length;
    while (end > 0) {
        const char = raw[end - 1];
        const text = raw.slice(0, end);
        if (/[.,!?;:'"\]}*_~|]/.test(char)) end -= 1;
        else if (char === ')' && text.split(')').length > text.split('(').length) end -= 1;
        else break;
    }
    return [raw.slice(0, end), raw.slice(end)];
}

function link(raw) {
    const [href, rest] = splitLink(raw);
    let url;
    try { url = new URL(href); } catch { return [raw]; }
    if (!url.hostname) return [raw];
    const own = url.origin === location.origin;
    return [h('a', { href: url.href, target: own ? undefined : '_blank', rel: own ? undefined : 'noopener noreferrer nofollow' }, href), rest];
}

function inline(text, context, depth) {
    const parts = [];
    let last = 0;
    for (const match of text.matchAll(TOKENS)) {
        if (match.index > last) parts.push(text.slice(last, match.index));
        last = match.index + match[0].length;
        const [, block, code, bold, strike, spoiler, italic, url, name] = match;
        const nested = (value) => (depth < 3 ? inline(value, context, depth + 1) : [value]);
        if (block !== undefined) parts.push(h('pre', {}, h('code', {}, block.replace(/^\n+|\n+$/g, ''))));
        else if (code !== undefined) parts.push(h('code', {}, code));
        else if (bold !== undefined) parts.push(h('strong', {}, ...nested(bold)));
        else if (strike !== undefined) parts.push(h('s', {}, ...nested(strike)));
        else if (spoiler !== undefined) parts.push(spoilerNode(nested(spoiler)));
        else if (italic !== undefined) parts.push(h('em', {}, ...nested(italic)));
        else if (url !== undefined) parts.push(...link(url));
        else {
            const clean = name.replace(/[.-]+$/, '');
            if (!clean) { parts.push(match[0]); continue; }
            parts.push(h('button', {
                type: 'button', class: `mention${clean === context.me ? ' mention-me' : ''}`,
                on: { click: () => context.openProfile(clean) },
            }, `@${clean}`), name.slice(clean.length));
        }
    }
    if (last < text.length) parts.push(text.slice(last));
    return parts;
}

function spoilerNode(content) {
    const node = h('button', { type: 'button', class: 'spoiler', 'aria-label': 'Text ascuns, apasă pentru a-l vedea' },
        h('span', {}, ...content));
    node.addEventListener('click', () => {
        const shown = h('span', { class: 'spoiler shown' });
        shown.append(...node.firstChild.childNodes);
        node.replaceWith(shown);
    });
    return node;
}

/** Format message text as nodes. Consecutive "> " lines become a quote. */
export function richText(text, context) {
    const parts = [];
    let quote = [];
    let plain = [];
    const flushPlain = () => { if (plain.length) parts.push(...inline(plain.join('\n'), context, 0)); plain = []; };
    const flushQuote = () => { if (quote.length) parts.push(h('blockquote', {}, ...inline(quote.join('\n'), context, 0))); quote = []; };
    if (text.includes('```')) return inline(text, context, 0);
    for (const line of text.split('\n')) {
        if (line.startsWith('> ')) { flushPlain(); quote.push(line.slice(2)); } else { flushQuote(); plain.push(line); }
    }
    flushPlain();
    flushQuote();
    return parts;
}

export function mentions(text, name) {
    return [...text.matchAll(/(?<![\w@])@([A-Za-z0-9_.-]{1,150})/g)]
        .some((match) => match[1] === name || match[1].replace(/[.-]+$/, '') === name);
}

/** One or two emoji alone are shown large. */
export const isEmojiOnly = (text) => /^(?:\p{Extended_Pictographic}[\p{Emoji_Modifier}\u200d\ufe0f\p{Extended_Pictographic}]*\s*){1,3}$/u.test(text);
