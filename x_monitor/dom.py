"""DOM scripts shared by the live collector and Chromium fixture tests."""

# Deliberately do not inspect tweetText here: persisted IDs stop at this stage.
DISCOVER = r"""(article, expectedAccount) => {
    const belongsToArticle = node => node.closest('article') === article;
    if (!article.matches('[data-testid="tweet"]')) {
        // Guest navigation frames use role=link (older) or role=article (current).
        // Neither role alone is an identity: frame, own timestamp and author must agree.
        const frame = article.parentElement;
        if (!frame?.matches('[role="link"][data-href][data-navigation-stop], [role="article"][data-href][data-navigation-stop]') ||
            frame.matches('[data-slot="embedded-tweet-frame"]')) return {kind: 'unrecognized'};
        const match = frame.getAttribute('data-href').match(/^\/([A-Za-z0-9_]+)\/status\/(\d+)$/);
        if (!match) return {kind: 'unrecognized'};
        const timestamps = [...article.querySelectorAll('a[data-base-ui-tooltip-trigger][href]')]
            .filter(belongsToArticle).filter(a => a.getAttribute('href') === frame.getAttribute('data-href'));
        const profiles = [...article.querySelectorAll('[data-anchor-to-hovered-child] a[href]')]
            .filter(belongsToArticle).filter(a => a.getAttribute('href').toLowerCase() === `/${match[1].toLowerCase()}`);
        if (timestamps.length !== 1 || !profiles.length) return {kind: 'unrecognized'};
        return {kind: match[1].toLowerCase() === expectedAccount.toLowerCase() ? 'candidate' : 'other_author',
            id: match[2], author: match[1], url: `https://x.com/${match[1]}/status/${match[2]}`,
            published_at: null, published_at_source: 'snowflake_id',
            published_at_display: timestamps[0].textContent.trim(), layout: 'public_guest'};
    }
    // X's primary timestamp is in the User-Name header; quoted cards are outside it.
    // Do not fall back to arbitrary status links when the header cannot be recognized.
    const headers = [...article.querySelectorAll('[data-testid="User-Name"]')]
        .filter(belongsToArticle)
        .filter(h => !h.closest('[data-testid="quoteTweet"], [data-testid="card.wrapper"], [role="link"]'));
    const candidates = [];
    for (const header of headers) {
        for (const time of header.querySelectorAll('time')) {
            const anchor = time.closest('a[href]');
            if (!anchor || !header.contains(anchor)) continue;
            let url;
            try { url = new URL(anchor.getAttribute('href'), 'https://x.com'); } catch { continue; }
            if (!['x.com', 'www.x.com', 'twitter.com', 'www.twitter.com'].includes(url.hostname)) continue;
            const match = url.pathname.match(/^\/([A-Za-z0-9_]+)\/status\/(\d+)\/?$/);
            if (match) candidates.push({id: match[2], author: match[1],
                published_at: time.getAttribute('datetime'), url: `https://x.com/${match[1]}/status/${match[2]}`});
        }
    }
    const unique = [...new Map(candidates.map(c => [`${c.author.toLowerCase()}/${c.id}`, c])).values()];
    if (unique.length !== 1) return {kind: 'unrecognized'};
    const identity = unique[0];
    if (identity.author.toLowerCase() !== expectedAccount.toLowerCase()) return {kind: 'other_author', ...identity};
    return {kind: 'candidate', ...identity};
}"""

EXTRACT = r"""article => {
    const own = node => {
        const card = node.closest('[data-testid="quoteTweet"], [data-testid="card.wrapper"], [role="link"]');
        return node.closest('article') === article && !(card && article.contains(card));
    };
    // Repost metadata is analyzed only for unseen IDs.
    const contexts = [...article.querySelectorAll('[data-testid="socialContext"], [data-slot="social-context"]')].filter(own);
    const repost = contexts.some(c => c.querySelector('[data-testid="retweet"]') ||
        /\b(reposted|retweeted)\b|已转帖|已轉發|转推了|轉推了/.test(c.textContent.toLowerCase()));
    if (repost) return {repost: true};
    const textSelector = article.matches('[data-testid="tweet"]') ? '[data-testid="tweetText"]' : 'div[dir="auto"][lang]';
    const text = [...article.querySelectorAll(textSelector)].filter(own)
        .map(n => n.innerText).join('\n');
    const quote = !!article.querySelector('[data-testid="quoteTweet"], [data-slot="embedded-tweet-frame"]') ||
        [...article.querySelectorAll('[data-testid="card.wrapper"], [role="link"]')]
            .some(card => !!card.querySelector('a[href*="/status/"]'));
    // This is evidence, not a heuristic based on @mentions in the tweet body.
    const reply = [...article.querySelectorAll('[data-testid="replyingTo"]')].some(own);
    return {text, post_kind: quote ? 'quote' : 'original', reply_evidence: reply,
        reply_classification: reply ? 'explicit_reply' : 'unknown'};
}"""

PAGE_SIGNALS = r"""() => {
    const shown = el => el && el.getClientRects().length > 0 && getComputedStyle(el).visibility !== 'hidden';
    const visible = selector => [...document.querySelectorAll(selector)].some(shown);
    const outsideTweet = node => !node.closest('article');
    const texts = selector => [...document.querySelectorAll(selector)].filter(shown).filter(outsideTweet).map(n => n.innerText).join('\n');
    // Only visible shell text, never cached tweet bodies or hidden application bundles.
    const walker = document.createTreeWalker(document.body, NodeFilter.SHOW_TEXT);
    const fragments = [];
    while (walker.nextNode()) {
        const node = walker.currentNode;
        const parent = node.parentElement;
        if (parent && !parent.closest('article, script, style, noscript') && shown(parent)) {
            fragments.push(node.textContent);
        }
    }
    const body = fragments.join('\n');
    const dialogs = texts('[role="dialog"]');
    const errors = texts('[data-testid="error-detail"], [data-testid="emptyState"], [role="alert"]');
    return {
        login: visible('input[autocomplete="username"], input[name="password"], input[autocomplete="current-password"]') ||
            /log in to x|sign in to x|登录 x|登入 x/i.test(dialogs),
        verification: visible('iframe[src*="arkoselabs"], iframe[src*="recaptcha"], iframe[src*="hcaptcha"]') ||
            /verify you are human|authenticate your account|unusual activity|确认你是真人|验证你的身份/i.test(body),
        error: /something went wrong|try again|rate limit|出错了|出現問題|重试|重試|account suspended|此账号已被冻结|these posts are protected|these tweets are protected|此账号的帖子受保护|these posts aren.t loading/i.test(errors + '\n' + body),
        empty: /hasn.t posted|hasn.t tweeted|no posts yet|还没有发布|尚未發佈/i.test(errors),
        // A readable guest preview is not a hard login gate. Preserve its tweets,
        // but never equate this partial view with a verified latest timeline.
        preview_limited: /查看.{0,80}完整个人资料|view.{0,80}full profile|继续前往\s*X|continue to X/i.test(body),
        guest_prompt: /登录或注册\s*X|log in or sign up(?: to)?\s*X|查看最新动态并加入对话/i.test(body)
    };
}"""
