import glob
import os
import shutil
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import yt_dlp
from tqdm import tqdm

AUDIO_EXTS = ('.mp3', '.m4a', '.webm', '.opus', '.ogg')
MP3_BITRATE = '64'  # kbps，讲话类内容足够清楚，体积大约只有原来的三分之一
BILIBILI_DOMAINS = ('bilibili.com', 'b23.tv')
MAX_WORKERS = 3
MAX_RETRIES = 3
RETRY_DELAYS = (5, 15, 30)
COOKIE_LOCK = threading.Lock()
TMP_LOCK = threading.Lock()
TMP_DIR_NAME = '.download_tmp'
CHROME_COOKIES = os.path.expanduser(
    '~/Library/Application Support/Google/Chrome/Default/Cookies'
)
STAGE_LABELS = {
    'prepare': '准备中',
    'extract': '正在解析链接',
    'download': '正在下载',
    'convert': '正在转换成 MP3',
    'save': '正在保存文件',
    'done': '已完成',
    'failed': '失败',
}


def is_bilibili(url):
    return any(domain in url for domain in BILIBILI_DOMAINS)


def cookie_opts(use_cookies=False):
    """仅在需要登录态时复用本机 Chrome 登录信息。"""
    if use_cookies and os.path.exists(CHROME_COOKIES):
        return {'cookiesfrombrowser': ('chrome',)}
    return {}


def js_runtime_opts():
    """YouTube 默认只启用 deno；本机若只有 node，也要显式打开。"""
    runtimes = {}
    for name in ('deno', 'node', 'bun'):
        path = shutil.which(name)
        if path:
            runtimes[name] = {'path': path}
    return runtimes


def needs_cookie_retry(message):
    lowered = str(message or '').lower()
    return any(token in lowered for token in (
        'sign in to confirm',
        'not a bot',
        'login required',
        'requested format is not available',
        'only images are available',
        'confirm you’re not a bot',
        "confirm you're not a bot",
    ))


def list_audio_files(download_directory):
    files = []
    for ext in AUDIO_EXTS:
        files.extend(glob.glob(os.path.join(download_directory, f'*{ext}')))
    return files


def make_work_directory(download_directory):
    tmp_root = os.path.join(download_directory, TMP_DIR_NAME)
    with TMP_LOCK:
        os.makedirs(tmp_root, exist_ok=True)
        return tempfile.mkdtemp(prefix='job_', dir=tmp_root)


def reset_work_directory(work_directory):
    if not os.path.isdir(work_directory):
        os.makedirs(work_directory, exist_ok=True)
        return
    for name in os.listdir(work_directory):
        path = os.path.join(work_directory, name)
        if os.path.isdir(path):
            shutil.rmtree(path, ignore_errors=True)
        else:
            try:
                os.remove(path)
            except OSError:
                pass


def move_finished_audio(work_directory, download_directory):
    moved = []
    for path in list_audio_files(work_directory):
        if not path.lower().endswith('.mp3'):
            continue
        destination = os.path.join(download_directory, os.path.basename(path))
        os.replace(path, destination)
        moved.append(destination)
    return moved


def cleanup_work_directory(work_directory, download_directory):
    shutil.rmtree(work_directory, ignore_errors=True)
    tmp_root = os.path.join(download_directory, TMP_DIR_NAME)
    with TMP_LOCK:
        try:
            if os.path.isdir(tmp_root) and not os.listdir(tmp_root):
                os.rmdir(tmp_root)
        except OSError:
            pass


def format_size(num_bytes):
    if num_bytes is None:
        return '?'
    size = float(num_bytes)
    for unit in ('B', 'KB', 'MB', 'GB'):
        if size < 1024 or unit == 'GB':
            if unit == 'B':
                return f'{int(size)} {unit}'
            if size >= 100:
                return f'{size:.0f} {unit}'
            return f'{size:.1f} {unit}'
        size /= 1024
    return f'{size:.1f} TB'


def format_speed(speed):
    if not speed:
        return '速度计算中'
    return f'{format_size(speed)}/s'


def format_eta(seconds):
    if seconds is None:
        return '剩余时间计算中'
    seconds = max(0, int(seconds))
    if seconds <= 1:
        return '即将完成'
    minutes, secs = divmod(seconds, 60)
    hours, minutes = divmod(minutes, 60)
    if hours:
        return f'还剩 {hours} 小时 {minutes} 分'
    if minutes:
        return f'还剩 {minutes} 分 {secs:02d} 秒'
    return f'还剩 {secs} 秒'


def shorten_text(text, width=26):
    text = ' '.join(str(text or '').split())
    if len(text) <= width:
        return text
    return text[: width - 1] + '…'


def humanize_error(message):
    text = str(message or '').strip()
    lowered = text.lower()
    if 'sign in to confirm' in lowered or 'not a bot' in lowered:
        return 'YouTube 需要登录验证。请先用 Chrome 打开并登录 YouTube，然后再试一次。'
    if 'cookies are no longer valid' in lowered:
        return 'Chrome 里的 YouTube 登录已过期。请重新登录后再试。'
    if 'private video' in lowered:
        return '这是私密视频，当前账号没有权限下载。'
    if 'video unavailable' in lowered:
        return '这个视频目前无法访问。'
    if 'http error 403' in lowered:
        return '下载被拒绝了，请稍后重试，或先重新登录 YouTube。'
    if '412' in lowered or 'precondition failed' in lowered:
        return 'B 站请求被限流了，请稍后重试，或减少同时下载的数量。'
    if 'requested format is not available' in lowered or 'only images are available' in lowered:
        return '没有解析到可下载的音频。请稍后重试，或先用 Chrome 登录 YouTube。'
    if 'timed out' in lowered or 'timeout' in lowered:
        return '连接超时了。请检查网络后重试。'
    last_line = text.splitlines()[-1] if text else '下载失败'
    return last_line[:180]


class DownloadLogger:
    def __init__(self, progress):
        self.progress = progress
        self.last_error = None
        self.cookie_warned = False

    def debug(self, message):
        pass

    def warning(self, message):
        if 'cookies are no longer valid' in message and not self.cookie_warned:
            self.cookie_warned = True
            self.progress.write('提示：Chrome 里的 YouTube 登录可能已过期，如果下载失败，请重新登录后再试。')

    def error(self, message):
        self.last_error = message


class DownloadProgress:
    """把解析、下载、转码合成一条更容易看懂的进度。"""

    def __init__(self, total_items):
        self.total_items = max(1, total_items)
        self.lock = threading.Lock()
        self.items = {}
        self.success = 0
        self.failed = 0
        self.finished = 0
        self.bar = tqdm(
            total=self.total_items * 1000,
            desc='下载进度',
            dynamic_ncols=True,
            mininterval=0.15,
            smoothing=0.1,
            colour='cyan',
            bar_format='{percentage:5.1f}%|{bar:28}| {desc}',
        )

    def start_item(self, url):
        with self.lock:
            self.items[url] = {
                'title': '等待开始',
                'stage': 'prepare',
                'percent': 0.0,
                'detail': '即将开始',
            }
            self._refresh_locked()

    def update_item(self, url, *, title=None, stage=None, percent=None, detail=None):
        with self.lock:
            item = self.items.setdefault(url, {
                'title': '等待开始',
                'stage': 'prepare',
                'percent': 0.0,
                'detail': '',
            })
            if title:
                item['title'] = title
            if stage:
                item['stage'] = stage
            if percent is not None:
                item['percent'] = max(item['percent'], min(100.0, percent))
            if detail is not None:
                item['detail'] = detail
            self._refresh_locked()

    def get_title(self, url, default=None):
        with self.lock:
            return self.items.get(url, {}).get('title') or default

    def finish_item(self, url, ok, title=None, message=None):
        with self.lock:
            item = self.items.setdefault(url, {
                'title': title or url,
                'stage': 'done' if ok else 'failed',
                'percent': 100.0,
                'detail': '',
            })
            if title:
                item['title'] = title
            item['stage'] = 'done' if ok else 'failed'
            item['percent'] = 100.0
            item['detail'] = '已保存' if ok else (message or '下载失败')
            self.finished += 1
            if ok:
                self.success += 1
            else:
                self.failed += 1
            self._refresh_locked()
            name = shorten_text(item['title'], 36)
            if ok:
                self.bar.write(f'✓ 已保存：{name}')
            else:
                self.bar.write(f'✗ 未完成：{name}')
                self.bar.write(f'  原因：{item["detail"]}')

    def write(self, message):
        self.bar.write(message)

    def close(self):
        with self.lock:
            self._refresh_locked()
        self.bar.close()

    def _refresh_locked(self):
        total_percent = 0.0
        active = []
        for item in self.items.values():
            total_percent += item['percent']
            if item['stage'] not in ('done', 'failed'):
                active.append(item)

        self.bar.n = int(total_percent * 10)
        if active:
            parts = []
            for item in active[:MAX_WORKERS]:
                stage = STAGE_LABELS.get(item['stage'], '处理中')
                title = shorten_text(item['title'], 14)
                parts.append(f'{stage}《{title}》')
            current_text = f'同时进行 {len(active)} 个：' + '；'.join(parts)
        elif self.finished >= self.total_items:
            current_text = '全部任务已结束'
        elif self.finished:
            current_text = '准备下一批'
        else:
            current_text = '准备开始'

        self.bar.set_description_str(
            f'完成 {self.finished}/{self.total_items}  '
            f'成功 {self.success}  失败 {self.failed}  |  {current_text}',
            refresh=True,
        )


def build_ydl_opts(download_directory, progress, url, logger, use_cookies=False):
    stable_speed = {'value': None}
    stable_eta = {'value': None}

    def progress_hook(status):
        info = status.get('info_dict') or {}
        title = info.get('title') or '未知标题'
        state = status.get('status')
        if state == 'downloading':
            downloaded = status.get('downloaded_bytes') or 0
            total = status.get('total_bytes') or status.get('total_bytes_estimate')
            fraction = (downloaded / total) if total else 0
            percent = 8 + fraction * 80
            speed = status.get('speed')
            eta = status.get('eta')
            # 分片切换时瞬时速度会突然掉下去，沿用上一次稳定值，避免剩余时间乱跳
            if speed and speed >= 50 * 1024:
                stable_speed['value'] = speed
                if eta is not None:
                    stable_eta['value'] = eta
            elif stable_speed['value']:
                speed = stable_speed['value']
                eta = stable_eta['value'] if eta is None or eta > 30 * 60 else eta
            detail = (
                f'{format_size(downloaded)} / {format_size(total)}  '
                f'{format_speed(speed)}  '
                f'{format_eta(eta)}'
            )
            progress.update_item(
                url, title=title, stage='download', percent=percent, detail=detail
            )
        elif state == 'finished':
            progress.update_item(
                url,
                title=title,
                stage='convert',
                percent=90,
                detail='下载完成，准备转换',
            )
        elif state == 'error':
            progress.update_item(
                url, title=title, stage='failed', detail='下载中断'
            )

    def postprocessor_hook(status):
        info = status.get('info_dict') or {}
        title = info.get('title') or '未知标题'
        processor = status.get('postprocessor')
        state = status.get('status')
        if processor == 'FFmpegExtractAudio' and state in ('started', 'processing'):
            progress.update_item(
                url,
                title=title,
                stage='convert',
                percent=94,
                detail='正在提取并转换音频',
            )
        elif processor == 'MoveFiles' and state in ('started', 'processing'):
            progress.update_item(
                url,
                title=title,
                stage='save',
                percent=98,
                detail='正在写入目标文件夹',
            )
        elif state == 'finished' and processor in ('FFmpegExtractAudio', 'MoveFiles'):
            progress.update_item(
                url, title=title, stage='save', percent=99, detail='即将完成'
            )

    opts = {
        'format': 'worstaudio/bestaudio/best',
        'outtmpl': os.path.join(download_directory, '%(title)s.%(ext)s'),
        'noplaylist': False,
        'quiet': True,
        'noprogress': True,
        'logger': logger,
        'progress_hooks': [progress_hook],
        'postprocessor_hooks': [postprocessor_hook],
        'postprocessors': [{
            'key': 'FFmpegExtractAudio',
            'preferredcodec': 'mp3',
            'preferredquality': MP3_BITRATE,
        }],
        'postprocessor_args': {
            'extractaudio': ['-ar', '22050', '-ac', '1'],
        },
        'retries': 10,
        'fragment_retries': 10,
        'socket_timeout': 30,
        'remote_components': ['ejs:github'],
    }
    runtimes = js_runtime_opts()
    if runtimes:
        opts['js_runtimes'] = runtimes
    if is_bilibili(url):
        # B 站反爬要求 Origin/Referer，否则返回 412
        opts['http_headers'] = {
            'Origin': 'https://www.bilibili.com',
            'Referer': 'https://www.bilibili.com/',
        }
        opts['sleep_interval'] = 2
        opts['max_sleep_interval'] = 5
    opts.update(cookie_opts(use_cookies))
    return opts


def download_video(url, download_directory, progress=None):
    """下载单个视频并转换为 MP3，同时更新友好进度显示。"""
    download_directory = os.path.abspath(download_directory)
    os.makedirs(download_directory, exist_ok=True)
    own_progress = progress is None
    if own_progress:
        progress = DownloadProgress(1)

    progress.start_item(url)
    progress.update_item(url, stage='extract', percent=3, detail='正在读取视频信息')
    work_directory = None
    logger = DownloadLogger(progress)
    title = url

    last_error = None
    use_cookies = False
    cookie_retried = False
    try:
        work_directory = make_work_directory(download_directory)
        for attempt in range(MAX_RETRIES + 1):
            logger.last_error = None
            reset_work_directory(work_directory)
            try:
                with yt_dlp.YoutubeDL(
                    build_ydl_opts(work_directory, progress, url, logger, use_cookies=use_cookies)
                ) as ydl:
                    if use_cookies:
                        with COOKIE_LOCK:
                            ydl.cookiejar
                    retcode = ydl.download([url])
                    title = progress.get_title(url, title)

                if retcode:
                    raise Exception(logger.last_error or f'yt-dlp 退出码 {retcode}')

                moved = move_finished_audio(work_directory, download_directory)
                if not moved:
                    raise Exception('下载结束了，但文件夹里没有音频文件')

                progress.finish_item(url, True, title=title)
                return True
            except Exception as e:
                last_error = logger.last_error or e
                error_text = str(last_error).lower()
                if (
                    not cookie_retried
                    and not use_cookies
                    and cookie_opts(True)
                    and needs_cookie_retry(last_error)
                ):
                    cookie_retried = True
                    use_cookies = True
                    progress.write(f'未登录解析失败，改用 Chrome 登录信息重试：{shorten_text(url, 48)}')
                    progress.update_item(url, stage='extract', percent=3, detail='改用登录信息重试')
                    continue
                can_retry = (
                    is_bilibili(url)
                    and ('412' in error_text or 'precondition failed' in error_text)
                    and attempt < MAX_RETRIES - 1
                )
                if not can_retry:
                    raise
                delay = RETRY_DELAYS[attempt]
                progress.write(f'B 站限流，{delay} 秒后重试：{shorten_text(url, 48)}')
                progress.update_item(
                    url, stage='extract', percent=3, detail=f'限流重试 {attempt + 1}/{MAX_RETRIES}'
                )
                time.sleep(delay)
        raise Exception(last_error or '下载失败')
    except Exception as e:
        message = humanize_error(logger.last_error or last_error or e)
        progress.finish_item(url, False, title=title, message=message)
        return False
    finally:
        if work_directory:
            cleanup_work_directory(work_directory, download_directory)
        if own_progress:
            progress.close()


def download_from_file(file_path, download_directory, max_workers=MAX_WORKERS):
    """从文本文件中读取URL并下载视频。"""
    with open(file_path, 'r') as file:
        urls = [url.strip() for url in file.readlines() if url.strip()]

    if not urls:
        print('这个文件里没有可用的链接。')
        return 0, 0

    max_workers = max(1, min(max_workers, len(urls), MAX_WORKERS))
    # B 站对并发请求敏感，同时发起多个请求会触发 412 限流
    if any(is_bilibili(url) for url in urls):
        max_workers = min(max_workers, 3)
        print(f'检测到 B 站链接，将同时下载 {max_workers} 个（避免 412 限流）')

    print(f'准备下载 {len(urls)} 个音频')
    print(f'同时下载：{max_workers} 个，完成一个就会立刻开始下一个')
    print(f'保存位置：{os.path.abspath(download_directory)}')
    print(f'输出格式：{MP3_BITRATE} kbps 单声道 MP3，适合听讲话，体积更小。')
    print('下载过程中会显示当前阶段、速度和剩余时间。\n')

    progress = DownloadProgress(len(urls))

    def download_with_progress(url):
        return download_video(url, download_directory, progress=progress)

    try:
        with ThreadPoolExecutor(max_workers=max_workers) as executor:
            results = list(executor.map(download_with_progress, urls))
    finally:
        progress.close()

    successful_downloads = sum(1 for r in results if r)
    failed_downloads = len(urls) - successful_downloads
    return successful_downloads, failed_downloads


def print_summary(successful, failed, download_directory):
    print('\n======= 下载结果 =======')
    print(f'成功：{successful}  个')
    print(f'失败：{failed}  个')
    print(f'保存位置：{os.path.abspath(download_directory)}')
    if successful:
        files = sorted(list_audio_files(os.path.abspath(download_directory)))
        if files:
            print('最近生成的文件：')
            for path in files[-5:]:
                print(f'  - {os.path.basename(path)}')
    if failed:
        print('失败的项目没有写入文件夹。可以根据上面的原因处理后重试。')
    print('========================')


def main():
    download_directory = './downloaded'
    os.makedirs(download_directory, exist_ok=True)

    input_value = input('请输入视频URL，或包含URL的文本文件路径：').strip()
    if not input_value:
        print('没有输入内容，已退出。')
        return

    if os.path.isfile(input_value):
        successful, failed = download_from_file(input_value, download_directory)
        print_summary(successful, failed, download_directory)
        if failed and successful:
            print('部分下载已完成，可以先去文件夹查看成功的文件。')
        elif successful and not failed:
            print('全部下载完成，可以去文件夹查看了。')
    else:
        print(f'保存位置：{os.path.abspath(download_directory)}\n')
        if download_video(input_value, download_directory):
            print_summary(1, 0, download_directory)
            print('下载完成，可以去文件夹查看了。')
        else:
            print_summary(0, 1, download_directory)


if __name__ == '__main__':
    main()
