/**
 * 「LLENS のタブが 0 枚になった後に開いたタブはサインアウト済み」の回帰テスト。
 *
 * 守る 2 点:
 *   1. 複数タブで再ログインを求めない — ログインを確かめたタブがいれば、新しいタブは `joined`。
 *      リロード(印あり)は問い合わせずに `marked`。
 *   2. LLENS のタブが 0 枚になった後に開いたタブは `alone`(呼び出し側がサインアウトする)。
 *      読み込み途中のタブ・サインアウトしたタブ・閉じたタブは答えない。自分の問い合わせに
 *      自分で答えない。戻る/進むで戻ったタブは印があっても問い合わせる。
 *
 * タブ = createTabPresence のインスタンス 1 つ + sessionStorage 1 つ(タブごとに別)。
 * BroadcastChannel は Node 組み込みのもの(同じプロセスの別インスタンスに届く)を使う。
 */
import { describe, it, expect, afterEach, vi } from 'vitest';

import {
	createTabPresence,
	revokeStaleSession,
	signoutOnCloseEnabled,
	SIGN_IN_PENDING_KEY,
	TAB_MARK_KEY
} from './tab-presence';

const WAIT_MS = 80;

let channelSeq = 0;
let channelName = '';
const opened: ReturnType<typeof createTabPresence>[] = [];

const memoryStorage = (initial: Record<string, string> = {}) => {
	const map = new Map(Object.entries(initial));
	return {
		getItem: (key: string) => map.get(key) ?? null,
		setItem: (key: string, value: string) => void map.set(key, value),
		removeItem: (key: string) => void map.delete(key),
		map
	};
};

/** タブを 1 つ開く(問い合わせに答え始めるところまで = root layout の読み込み)。 */
const openTab = ({
	storage = memoryStorage(),
	isBackForward = false
}: { storage?: ReturnType<typeof memoryStorage>; isBackForward?: boolean } = {}) => {
	const tab = createTabPresence({ storage, isBackForward, channelName, waitMs: WAIT_MS });
	tab.listen();
	opened.push(tab);
	return { tab, storage };
};

/** サインイン済みのタブ(ログインを確かめ終えた)。 */
const openSignedInTab = () => {
	const opened = openTab();
	opened.tab.markSignedIn();
	return opened;
};

const newChannel = () => {
	channelName = `nucllei:test-tab-presence:${process.pid}:${++channelSeq}`;
};

afterEach(() => {
	for (const tab of opened.splice(0)) {
		tab.close();
	}
	vi.unstubAllGlobals();
	vi.useRealTimers();
});

describe('tab presence', () => {
	it('ほかに LLENS のタブが無ければ alone', async () => {
		newChannel();
		const { tab } = openTab();
		expect(await tab.check()).toBe('alone');
	});

	it('ログインを確かめたタブがいれば、新しいタブは joined(再ログインを求めない)', async () => {
		newChannel();
		openSignedInTab();
		const { tab } = openTab();
		expect(await tab.check()).toBe('joined');
	});

	it('サインイン済みのタブが複数あっても joined', async () => {
		newChannel();
		openSignedInTab();
		openSignedInTab();
		const { tab } = openTab();
		expect(await tab.check()).toBe('joined');
	});

	it('リロード(印あり)は問い合わせずに marked — ほかのタブが無くても外れない', async () => {
		newChannel();
		const first = openSignedInTab();
		first.tab.close();
		// 同じ sessionStorage で読み込み直す
		const { tab } = openTab({ storage: first.storage });
		expect(await tab.check()).toBe('marked');
	});

	it('LLENS のタブを全部閉じた後に開いたタブは alone', async () => {
		newChannel();
		const a = openSignedInTab();
		const b = openSignedInTab();
		a.tab.close();
		b.tab.close();
		const { tab } = openTab();
		expect(await tab.check()).toBe('alone');
	});

	it('ログインを確かめていないタブ(印だけある・読み込み途中)は答えない', async () => {
		newChannel();
		// 印は持っているが、このページの読み込みではまだ確かめていない
		openTab({ storage: memoryStorage({ [TAB_MARK_KEY]: '1' }) });
		const { tab } = openTab();
		expect(await tab.check()).toBe('alone');
	});

	it('サインアウトした(印を消した)タブは答えない', async () => {
		newChannel();
		const a = openSignedInTab();
		a.tab.clearMark();
		expect(a.storage.map.has(TAB_MARK_KEY)).toBe(false);
		const { tab } = openTab();
		expect(await tab.check()).toBe('alone');
	});

	it('自分の問い合わせに自分で答えない', async () => {
		newChannel();
		const { tab } = openSignedInTab();
		expect(await tab.check({ ignoreMark: true })).toBe('alone');
	});

	it('戻る/進むで読み込み直したタブは、印があっても問い合わせる', async () => {
		newChannel();
		const storage = memoryStorage({ [TAB_MARK_KEY]: '1' });
		const { tab } = openTab({ storage, isBackForward: true });
		expect(await tab.check()).toBe('alone');

		openSignedInTab();
		const again = openTab({ storage, isBackForward: true });
		expect(await again.tab.check()).toBe('joined');
	});

	it('サインインしたタブは印を書き、以後の問い合わせに答える', async () => {
		newChannel();
		const a = openTab();
		expect(await a.tab.check()).toBe('alone');
		a.tab.markSignedIn();
		expect(a.storage.map.get(TAB_MARK_KEY)).toBe('1');

		const { tab } = openTab();
		expect(await tab.check()).toBe('joined');
	});

	it('OAuth から /auth に戻った 1 回だけ pending(印は 1 回で消える)', async () => {
		newChannel();
		const storage = memoryStorage();
		const a = openTab({ storage });
		a.tab.markSignInPending();
		expect(await a.tab.check({ onAuthPage: true })).toBe('pending');
		expect(storage.map.has(SIGN_IN_PENDING_KEY)).toBe(false);
		expect(await a.tab.check({ onAuthPage: true })).toBe('alone');
	});

	it('OAuth の印があっても /auth 以外では問い合わせる(印は消す)', async () => {
		newChannel();
		const storage = memoryStorage();
		const a = openTab({ storage });
		a.tab.markSignInPending();
		expect(await a.tab.check()).toBe('alone');
		expect(storage.map.has(SIGN_IN_PENDING_KEY)).toBe(false);
	});

	it('sessionStorage が使えなくても落ちない(毎回問い合わせる)', async () => {
		newChannel();
		const broken = {
			getItem: () => {
				throw new Error('denied');
			},
			setItem: () => {
				throw new Error('denied');
			},
			removeItem: () => {
				throw new Error('denied');
			}
		};
		const a = createTabPresence({ storage: broken, channelName, waitMs: WAIT_MS });
		a.listen();
		opened.push(a);
		a.markSignedIn();
		const { tab } = openTab();
		expect(await tab.check()).toBe('joined');
		expect(await a.check()).toBe('alone');
	});
});

describe('revokeStaleSession', () => {
	it('signout を cookie 付きで叩き、応答まで待つ', async () => {
		const fetchMock = vi.fn(async () => new Response('{}', { status: 200 }));
		vi.stubGlobal('fetch', fetchMock);
		await revokeStaleSession();
		expect(fetchMock).toHaveBeenCalledTimes(1);
		const [url, init] = fetchMock.mock.calls[0] as unknown as [string, RequestInit];
		expect(url).toMatch(/\/auths\/signout$/);
		expect(init.credentials).toBe('include');
	});

	it('待ち切れなければ要求を取り消して戻る(遅れた応答が新しい cookie を消さない)', async () => {
		let signal: AbortSignal | undefined;
		const fetchMock = vi.fn(
			(_url: string, init: RequestInit) =>
				new Promise<Response>((_resolve, reject) => {
					signal = init.signal ?? undefined;
					signal?.addEventListener('abort', () => reject(new DOMException('aborted')));
				})
		);
		vi.stubGlobal('fetch', fetchMock);
		await revokeStaleSession(30);
		expect(signal?.aborted).toBe(true);
	});

	it('不達でも投げない', async () => {
		vi.stubGlobal(
			'fetch',
			vi.fn(async () => {
				throw new TypeError('Failed to fetch');
			})
		);
		await expect(revokeStaleSession()).resolves.toBeUndefined();
	});
});

describe('ENABLE_SIGNOUT_ON_CLOSE が切られているとき', () => {
	it('問い合わせずに disabled(ほかのタブが無くてもサインアウトさせない)', async () => {
		newChannel();
		// 問い合わせが飛んだら拾えるよう、聞き耳のチャネルを張っておく
		const heard: unknown[] = [];
		const ear = new BroadcastChannel(channelName);
		ear.onmessage = (event) => heard.push(event.data);
		try {
			const { tab } = openTab();
			expect(await tab.check({ enabled: false })).toBe('disabled');
			await new Promise((resolve) => setTimeout(resolve, WAIT_MS));
			expect(heard).toEqual([]);
		} finally {
			ear.close();
		}
	});

	it('OAuth の印は消すが pending にはしない', async () => {
		newChannel();
		const storage = memoryStorage();
		const { tab } = openTab({ storage });
		tab.markSignInPending();
		expect(await tab.check({ onAuthPage: true, enabled: false })).toBe('disabled');
		expect(storage.map.has(SIGN_IN_PENDING_KEY)).toBe(false);
	});

	it('フラグは /api/config の features から読み、無ければ ON', () => {
		expect(signoutOnCloseEnabled({ features: { enable_signout_on_close: false } })).toBe(false);
		expect(signoutOnCloseEnabled({ features: { enable_signout_on_close: true } })).toBe(true);
		expect(signoutOnCloseEnabled({ features: {} })).toBe(true);
		expect(signoutOnCloseEnabled(null)).toBe(true);
	});
});
