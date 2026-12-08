/**
 * LLENS のタブが 0 枚になった後に開いたタブはサインアウト済みにする(共用端末の対策)。
 *
 * ログインの `token` cookie はセッション cookie(ブラウザの終了で消える — BE の
 * `set_session_cookie()`)。ただ、他のサイトのタブが残っているとブラウザは終了しないので、
 * サインアウトせずに LLENS のタブだけ閉じると、次の人が前の人のまま入れてしまう。
 * そこで「このタブはログイン済み」の印をタブごとに持ち、印の無いタブが起動したら
 * 生きている LLENS のタブがほかにいるかを聞く:
 *
 * - 印は sessionStorage(リロードでは残り、新しいタブには引き継がれない)。
 * - 印の無いタブは BroadcastChannel で問い合わせる。**このページの読み込みでログインを
 *   確かめ終えたタブだけ**が答える(印だけでは答えない — 読み込み途中のタブや、印ごと
 *   戻ってきたタブ同士で保証し合わないため)。
 *   - 返事があれば共有の cookie をそのまま使う(複数タブで再ログインを求めない)。
 *   - 返事が無ければ、呼び出し側がサーバでサインアウトして `/auth` へ送る。
 * - 戻る/進むで読み込み直したタブ(`back_forward`)と、bfcache から戻ったタブは、印があっても
 *   問い合わせからやり直す — 同じタブで別のサイトへ移っていた間は LLENS のタブが 0 枚だった
 *   かもしれない。
 *
 * 管理者が `ENABLE_SIGNOUT_ON_CLOSE`(`/api/config` の `features.enable_signout_on_close`)を
 * 切っていたら問い合わせない(`check` が `disabled` を返す)。
 *
 * 限界(README_API §4.1): ブラウザのセッション復元で戻ったタブには sessionStorage の印も戻る。
 * 破棄・凍結されたタブ(メモリ節約など)は返事をしないので、その間に開いたタブは
 * サインアウトする(安全側 — 残っていたタブも次の操作でサインイン画面へ戻る)。
 */

import { WEBUI_API_BASE_URL } from '$lib/constants';

/** 「このタブはログイン済み」の印(sessionStorage)。 */
export const TAB_MARK_KEY = 'nucllei:tab:signed-in';
/** OAuth でサインインしに出たタブの印(IdP から戻った 1 回だけ、問い合わせを飛ばす)。 */
export const SIGN_IN_PENDING_KEY = 'nucllei:tab:sign-in-pending';
export const TAB_CHANNEL = 'nucllei:tab-presence';
/** 返事を待つ上限。生きているタブは数 ms で答える — 0 枚のときだけこれだけ待たされる。 */
export const TAB_PROBE_WAIT_MS = 500;
/** `alone` のときのサインアウトを待つ上限。 */
export const STALE_SIGNOUT_TIMEOUT_MS = 5000;

type TabMessage = { type: 'probe'; from: string; id: string } | { type: 'present'; id: string };

type Storage = Pick<globalThis.Storage, 'getItem' | 'setItem' | 'removeItem'>;

/**
 * - `marked`: このタブは印を持っている(リロード)。問い合わせない。
 * - `joined`: ほかの LLENS のタブが答えた。共有の cookie をそのまま使う。
 * - `pending`: OAuth の IdP から戻ってきた。サーバが今 cookie を発行したところ。
 * - `alone`: ほかに LLENS のタブがいない。サインアウトしてから `/auth` へ。
 * - `disabled`: `ENABLE_SIGNOUT_ON_CLOSE` が切られている。問い合わせず、cookie をそのまま使う。
 */
export type TabPresenceResult = 'marked' | 'joined' | 'pending' | 'alone' | 'disabled';

/** `/api/config` からフラグを読む(既定 ON — 古い BE が項目を返さなくても働かせる)。 */
export const signoutOnCloseEnabled = (
	config: { features?: { enable_signout_on_close?: boolean } } | null | undefined
): boolean => config?.features?.enable_signout_on_close ?? true;

const randomId = () =>
	// crypto.randomUUID は secure context(HTTPS / localhost)でしか使えない — HTTP 配備がある
	`${Date.now().toString(36)}-${Math.random().toString(36).slice(2)}`;

export const createTabPresence = ({
	storage,
	isBackForward = false,
	channelName = TAB_CHANNEL,
	waitMs = TAB_PROBE_WAIT_MS
}: {
	storage: Storage | null;
	isBackForward?: boolean;
	channelName?: string;
	waitMs?: number;
}) => {
	const tabId = randomId();
	// このページの読み込みでログインを確かめ終えたか。問い合わせに答えるのはこれが true のときだけ
	let confirmed = false;
	let channel: BroadcastChannel | null = null;

	const read = (key: string) => {
		try {
			return storage?.getItem(key) ?? null;
		} catch {
			return null;
		}
	};
	const write = (key: string, value: string | null) => {
		try {
			if (value === null) {
				storage?.removeItem(key);
			} else {
				storage?.setItem(key, value);
			}
		} catch {
			// sessionStorage が使えない — 印が持てないので、毎回問い合わせになるだけ
		}
	};

	/** 問い合わせに答え始める。root layout の読み込み時に 1 回呼ぶ。 */
	const listen = () => {
		if (channel || typeof BroadcastChannel === 'undefined') {
			return;
		}
		channel = new BroadcastChannel(channelName);
		channel.onmessage = (event: MessageEvent<TabMessage>) => {
			const msg = event.data;
			if (msg?.type === 'probe' && msg.from !== tabId && confirmed) {
				channel?.postMessage({ type: 'present', id: msg.id } satisfies TabMessage);
			}
		};
	};

	const probe = (): Promise<boolean> => {
		if (typeof BroadcastChannel === 'undefined') {
			// 確かめようがない — 安全側(サインアウト)に倒す
			return Promise.resolve(false);
		}
		const id = randomId();
		// 答えを受けるのは別のインスタンス(自分の listen() のインスタンスは自分の probe に
		// 答えないよう from で弾く)
		const ask = new BroadcastChannel(channelName);
		return new Promise<boolean>((resolve) => {
			const finish = (found: boolean) => {
				clearTimeout(timer);
				ask.close();
				resolve(found);
			};
			const timer = setTimeout(() => finish(false), waitMs);
			ask.onmessage = (event: MessageEvent<TabMessage>) => {
				if (event.data?.type === 'present' && event.data.id === id) {
					finish(true);
				}
			};
			ask.postMessage({ type: 'probe', from: tabId, id } satisfies TabMessage);
		});
	};

	/**
	 * このタブがログインを続けてよいかを決める(サーバへは問い合わせない)。
	 * `onAuthPage`: `/auth` を開いている(OAuth の戻りを受けるのはここだけ)。
	 * `enabled`: `ENABLE_SIGNOUT_ON_CLOSE`(signoutOnCloseEnabled)。false なら問い合わせない。
	 */
	const check = async ({
		onAuthPage = false,
		ignoreMark = false,
		enabled = true
	}: {
		onAuthPage?: boolean;
		ignoreMark?: boolean;
		enabled?: boolean;
	} = {}): Promise<TabPresenceResult> => {
		const pending = read(SIGN_IN_PENDING_KEY);
		if (pending) {
			write(SIGN_IN_PENDING_KEY, null);
		}
		if (!enabled) {
			return 'disabled';
		}
		if (pending && onAuthPage) {
			return 'pending';
		}
		if (!ignoreMark && !isBackForward && read(TAB_MARK_KEY)) {
			return 'marked';
		}
		return (await probe()) ? 'joined' : 'alone';
	};

	/** ログインを確かめた(サインインした / cookie のセッションが生きていた)。 */
	const markSignedIn = () => {
		confirmed = true;
		write(TAB_MARK_KEY, '1');
	};

	/** サインアウトした / セッションが切れた。 */
	const clearMark = () => {
		confirmed = false;
		write(TAB_MARK_KEY, null);
	};

	/** OAuth の IdP へ出る直前に呼ぶ(戻ってきた /auth で問い合わせを飛ばすため)。 */
	const markSignInPending = () => {
		write(SIGN_IN_PENDING_KEY, '1');
	};

	const isConfirmed = () => confirmed;

	const close = () => {
		channel?.close();
		channel = null;
	};

	return { listen, check, markSignedIn, clearMark, markSignInPending, isConfirmed, close };
};

const browserStorage = (): Storage | null => {
	try {
		return typeof sessionStorage === 'undefined' ? null : sessionStorage;
	} catch {
		return null;
	}
};

const navigationType = (): string | undefined => {
	try {
		const [entry] = performance.getEntriesByType('navigation') as PerformanceNavigationTiming[];
		return entry?.type;
	} catch {
		return undefined;
	}
};

/** このタブのインスタンス。 */
export const tabPresence = createTabPresence({
	storage: browserStorage(),
	isBackForward: typeof window !== 'undefined' && navigationType() === 'back_forward'
});

/**
 * `alone` のとき、残っている cookie をサーバに消してもらう(httpOnly なので JS からは消せない)。
 *
 * 応答まで待つ。待ち切れなかったら要求を取り消す — 取り消さずに応答が遅れて届くと、
 * その間にサインインして発行された新しい cookie を消してしまう(信頼ヘッダの配備では
 * `/auth` を開いた直後に自動でサインインする)。取り消した場合も呼び出し側はログインを
 * 使わずに `/auth` へ送る(cookie が残っても、次に開いたタブでまた消しにいく)。
 */
export const revokeStaleSession = async (timeoutMs = STALE_SIGNOUT_TIMEOUT_MS) => {
	const controller = new AbortController();
	const timer = setTimeout(() => controller.abort(), timeoutMs);
	try {
		await fetch(`${WEBUI_API_BASE_URL}/auths/signout`, {
			method: 'GET',
			headers: { Accept: 'application/json' },
			credentials: 'include',
			signal: controller.signal
		});
	} catch {
		// 不達・取り消し — 呼び出し側はどのみちログインを使わない
	} finally {
		clearTimeout(timer);
	}
};
