<script>
  import { onMount } from 'svelte';
  import * as vault from '../lib/vault.js';
  import PairScan from './PairScan.svelte';
  import ReplacedLog from './ReplacedLog.svelte';
  import { listDevices, resetSyncMarks } from '../lib/app-sync.js';
  import { getProvider, setProvider, signOutCloud, getTransport, runSync, reconnectAndSync, syncState, describeError } from '../lib/sync-state.svelte.js';
  import { timeAgo } from '../lib/mood.js';
  import { YANDEX_ENABLED } from '../lib/config.js';

  let provider = $state(getProvider()); // 'yandex' | 'google' | null
  let connected = $state(false);
  let busy = $state(false);
  let error = $state('');
  let st = $state({ enabled: false, unlocked: false, vaultInFolder: false });
  // Whether the cloud folder has been looked at since connecting. Until it
  // has, "is there a vault?" has no answer: offering to create a passphrase
  // then (as a failed request used to) invites a second, conflicting vault.
  let checked = $state(false);
  let devices = $state([]);

  let pass = $state('');
  let pass2 = $state('');
  let recoveryShown = $state('');
  let recoveryInput = $state('');
  let useRecovery = $state(false);
  let scanning = $state(false);
  let pairInput = $state('');
  let showMyCode = $state(false);

  const providerName = $derived(
    provider === 'yandex' ? 'Яндекс.Диск' : provider === 'google' ? 'Google Drive' : 'облако'
  );

  // Rediscover persistent state on (re)mount so a tab switch doesn't forget
  // we're connected / set up.
  onMount(() => {
    provider = getProvider();
    st = { enabled: vault.isEncryptionEnabled(), unlocked: vault.isUnlocked(), vaultInFolder: false };
    if (provider) {
      connected = getTransport().isConnected();
      if (connected) run(refresh);
    }
  });

  async function refresh() {
    st = await vault.status(getTransport());
    checked = true;
    // Best-effort devices panel — answers "did my phone and PC meet?".
    try {
      devices = await listDevices(getTransport());
    } catch {
      devices = [];
    }
  }

  async function run(fn) {
    error = '';
    busy = true;
    try {
      await fn();
    } catch (e) {
      error = describeError(e, 'Не получилось');
    } finally {
      busy = false;
    }
  }

  function chooseProvider(name) {
    setProvider(name);
    provider = name;
    checked = false;
    connected = getTransport().isConnected();
    if (connected) run(refresh);
  }

  const connect = () => run(async () => {
    await getTransport().connect();
    connected = true;
    await refresh();
  });

  const enable = () => run(async () => {
    if (pass.length < 8) throw new Error('Пароль-фраза минимум 8 символов');
    if (pass !== pass2) throw new Error('Пароль-фразы не совпадают');
    const r = await vault.enableEncryption(getTransport(), pass);
    resetSyncMarks();     // a new key: nothing we merged before still applies
    recoveryShown = r.recoveryKey;
    pass = '';
    pass2 = '';
    await runSync({ silent: true });   // push our state right away
    await refresh();
  });

  const unlock = () => run(async () => {
    if (useRecovery) await vault.unlockWithRecovery(getTransport(), recoveryInput);
    else await vault.unlockWithPassphrase(getTransport(), pass);
    pass = '';
    recoveryInput = '';
    // Sync immediately: the whole point of unlocking is seeing the other
    // device's entries — don't make the user find the sync button too.
    await runSync({ silent: true });
    await refresh();
  });

  // Pairing: adopt the Vault Key from the code the desktop shows — no
  // passphrase typing on the phone. The transport is passed so the key is
  // VERIFIED against the folder's envelopes (a code scanned against the
  // wrong cloud/account fails loudly instead of silently never syncing).
  const adoptPair = (text) => run(async () => {
    await vault.adoptPairingCode(text, getTransport());
    resetSyncMarks();     // a new key: re-read the folder from scratch
    scanning = false;
    pairInput = '';
    await runSync({ silent: true });   // desktop entries appear immediately
    await refresh();
  });

  async function doSync() {
    error = '';
    // One shared path with the main-screen banner: connect if the cloud
    // session has lapsed (a tap is the only way to renew a Google token in
    // a browser), then sync.
    await reconnectAndSync();
    connected = getTransport().isConnected();
    if (syncState.status === 'error' && syncState.error) error = syncState.error;
    try {
      await refresh();   // the devices panel picks up the fresh snapshots
    } catch {
      // The sync error above already says why the cloud could not be reached.
    }
  }

  function lock() {
    vault.lock();
    refresh();
  }

  // Forget the key, the OAuth tokens AND the chosen provider → back to the
  // cloud-choice screen. Tokens must go too: keeping the year-long Yandex
  // token silently reused the previous account on the next connect.
  function switchCloud() {
    vault.lock();
    signOutCloud();
    provider = null;
    connected = false;
    checked = false;
    devices = [];
    st = { enabled: vault.isEncryptionEnabled(), unlocked: false, vaultInFolder: false };
  }
</script>

<div class="cloud">
  {#if recoveryShown}
    <div class="enc-recovery">
      <div class="enc-recovery-title">🔑 Запасной ключ восстановления</div>
      <code class="enc-recovery-key">{recoveryShown}</code>
      <p class="enc-recovery-hint">
        <b>Зачем он:</b> если вы забудете пароль-фразу, этот ключ — единственный способ
        вернуть доступ к зашифрованным данным.<br />
        <b>Что сделать:</b> сохраните его в надёжном месте — менеджер паролей или скриншот.
        Показывается один раз; любой, у кого он есть, сможет расшифровать дневник.
      </p>
      <button class="enc-done-btn" onclick={() => (recoveryShown = '')}>Я сохранил(а) ключ</button>
    </div>

  {:else if provider === 'yandex' && !YANDEX_ENABLED}
    <div class="cloud-status">Яндекс.Диск временно недоступен</div>
    <p class="hint">
      Яндекс не даёт браузеру читать файлы с Диска, поэтому синхронизация через него
      пока не работает. Записи на телефоне в сохранности. Можно подключить Google Drive,
      а Яндекс.Диск вернётся в одном из следующих обновлений.
    </p>
    <button class="row-btn" onclick={switchCloud}>Выбрать другое облако</button>

  {:else if st.unlocked}
    <div class="cloud-status">🔒 Зашифровано · {providerName}</div>
    <button class="save-btn" onclick={doSync} disabled={syncState.status === 'syncing'}>
      {syncState.status === 'syncing' ? 'Синхронизация…' : 'Синхронизировать'}
    </button>
    {#if syncState.status === 'auth'}
      <p class="hint">⚠ Сессия облака истекла — войдите заново, данные не пострадали.</p>
      <button class="row-btn" onclick={doSync} disabled={busy}>Войти в {providerName} заново</button>
    {:else}
      <p class="hint">
        {#if syncState.status === 'error'}⚠ {syncState.error}
        {:else}Последняя синхронизация: {timeAgo(syncState.lastSyncedAt)}{/if}
      </p>
    {/if}
    <ReplacedLog />
    {#if syncState.lastLocked}
      <!-- Which side holds the odd key decides what to do. Reading none of
           the others means this phone is the odd one out; reading some means
           the unreadable ones are stale. -->
      {#if syncState.lastLocked >= devices.filter((d) => !d.self).length}
        <p class="hint">
          ⚠ Этот телефон не может прочитать ни одно другое устройство: у него
          другой ключ. Нажмите «Заблокировать на этом устройстве» ниже и
          подключитесь заново по QR-коду с компьютера (Синхронизация →
          «Подключить телефон»). Записи на телефоне не пропадут.
        </p>
      {:else}
        <p class="hint">
          ⚠ Не удалось расшифровать данные {syncState.lastLocked} устройств(а):
          у них другой ключ. Если это старые устройства, уберите их на
          компьютере («убрать неактивное»). Если нет, переподключите их по
          QR-коду с компьютера.
        </p>
      {/if}
    {/if}
    {#if devices.length}
      <div class="dev-list">
        <div class="dev-title">Устройства в облаке</div>
        {#each devices as d (d.file)}
          <div class="dev-row">
            {d.self ? '📱' : '💻'} {d.name || (d.self ? 'это устройство' : 'устройство')}{d.self && d.name ? ' (это устройство)' : ''}
            · {d.id.slice(0, 8)}… · {d.at ? timeAgo(d.at) : 'ещё не синхронизировалось'}
          </div>
        {/each}
        {#if devices.length === 1 && devices[0].self}
          {#if provider === 'google'}
            <p class="hint">
              ⚠ Компьютер не виден. Важно: папка Google Drive на компьютере
              (через программу Google Drive) этому приложению <b>не видна</b> —
              на компьютере откройте Синхронизация → режим
              «Google Drive (напрямую)» → «Войти в Google» тем же аккаунтом.
            </p>
          {:else}
            <p class="hint">Пока только это устройство. Подключите компьютер — он появится здесь.</p>
          {/if}
        {/if}
      </div>
    {/if}
    <button class="link-btn" onclick={() => (showMyCode = !showMyCode)}>
      {showMyCode ? 'Скрыть код подключения' : 'Показать код для подключения компьютера'}
    </button>
    {#if showMyCode}
      <code class="enc-recovery-key">{vault.getPairingCode()}</code>
      <p class="hint">
        На компьютере: Синхронизация → «Ввести код подключения с другого устройства».
        ⚠️ Код открывает дневник — не пересылайте и не фотографируйте его.
      </p>
    {/if}
    <button class="link-btn" onclick={lock}>Заблокировать на этом устройстве</button>
    <button class="link-btn" onclick={switchCloud}>Сменить облако</button>

  {:else if !provider}
    <div class="cloud-status">Куда синхронизировать?</div>
    {#if YANDEX_ENABLED}
      <button class="row-btn" onclick={() => chooseProvider('yandex')}>🟡 Яндекс.Диск</button>
    {/if}
    <button class="row-btn" onclick={() => chooseProvider('google')}>☁️ Google Drive</button>
    <p class="hint">
      {#if YANDEX_ENABLED}
        В России — <b>Яндекс.Диск</b> (работает без VPN). Google Drive — если он у вас
        открывается.
      {:else}
        Яндекс.Диск временно недоступен и вернётся в одном из следующих обновлений.
        Google Drive в России может потребовать VPN.
      {/if}
      Данные в любом случае шифруются на телефоне, облако видит только шифротекст.
    </p>

  {:else if !connected}
    <button class="row-btn" onclick={connect} disabled={busy}>
      ☁️ {busy ? 'Подключение…' : `Подключить ${providerName}`}
    </button>
    <p class="hint">Ключ шифрования остаётся на устройстве — облако его не видит.</p>
    <button class="link-btn" onclick={() => { provider = null; connected = false; }}>
      Выбрать другое облако
    </button>

  {:else if !checked}
    <div class="cloud-status">
      {busy ? `Проверяю папку в ${providerName}…` : `Не удалось открыть папку в ${providerName}`}
    </div>
    {#if !busy}
      <button class="row-btn" onclick={() => run(refresh)}>Повторить</button>
      <button class="link-btn" onclick={switchCloud}>Сменить облако</button>
    {/if}

  {:else if st.vaultInFolder}
    <div class="cloud-status">🔒 Папка зашифрована — разблокируйте</div>

    {#if scanning}
      <PairScan onscan={adoptPair} oncancel={() => (scanning = false)} />
    {:else}
      <button class="row-btn" onclick={() => (scanning = true)}>
        📷 Сканировать код с компьютера
      </button>
      <p class="hint">
        На компьютере: Синхронизация → «Подключить телефон». Пароль-фраза не понадобится.
      </p>
    {/if}

    <div class="pair-sep">или введите пароль-фразу</div>
    {#if !useRecovery}
      <input class="field" type="password" bind:value={pass} placeholder="Пароль-фраза" />
      <button class="save-btn" onclick={unlock} disabled={busy}>Разблокировать</button>
      <button class="link-btn" onclick={() => (useRecovery = true)}>Использовать ключ восстановления</button>
    {:else}
      <input class="field" type="text" bind:value={recoveryInput} placeholder="Ключ восстановления" />
      <button class="save-btn" onclick={unlock} disabled={busy}>Разблокировать</button>
      <button class="link-btn" onclick={() => (useRecovery = false)}>Назад к паролю</button>
    {/if}
    <input class="field" type="text" bind:value={pairInput}
           placeholder="…или код подключения текстом" autocomplete="off" />
    {#if pairInput.trim()}
      <button class="save-btn" onclick={() => adoptPair(pairInput)} disabled={busy}>
        Подключить по коду
      </button>
    {/if}

  {:else}
    <div class="cloud-status">Придумайте пароль-фразу</div>
    <p class="hint">
      Этой фразой дневник шифруется перед отправкой в облако — без неё облачную
      синхронизацию не включить. Её же вы введёте, чтобы открыть дневник на другом
      устройстве, поэтому запомните её или сохраните в менеджере паролей.
    </p>
    <input class="field" type="password" bind:value={pass} placeholder="Пароль-фраза (мин. 8 символов)" />
    <input class="field" type="password" bind:value={pass2} placeholder="Повторите пароль-фразу" />
    <button class="save-btn" onclick={enable} disabled={busy}>Включить шифрование</button>
  {/if}

  {#if error}<p class="cloud-error">{error}</p>{/if}
</div>
