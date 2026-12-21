# autoloop 离线安装（麒麟 / 内网 Linux）

这个包不需要联网、不需要 pip、不需要 root（除非要装成开机自启的服务）。
解压后一条命令装完，依赖是打包时就放好的纯 Python wheel，安装时只是解压到本地。

## 一、拷过去

包里只放一个架构的编译轮子，装之前先看名字：`-linux-aarch64` 给飞腾/鲲鹏等 ARM 机，`-linux-x86_64` 给 Intel/AMD 机。装错架构时安装脚本会红字拦住，不会装一半。

```bash
# 优盘 / scp 都行
scp autoloop-offline-v0.22.61-linux-aarch64.zip user@麒麟机:/tmp/
```

## 二、装

统一用 `bash install.sh` 起手。麒麟上常见两种情况：U 盘是 FAT/exFAT、或者 `/tmp` 挂载带 `noexec`，这时 `./install.sh` 会报 `Permission denied`，改用 `bash install.sh` 就正常（脚本内容一样，只是不靠文件的可执行位）。

```bash
cd /tmp
unzip autoloop-offline-v0.22.61-linux-aarch64.zip
cd autoloop-offline-v0.22.61-linux-aarch64

# 装到 /opt/autoloop，数据在 ~/.agent-autoloop，监听 127.0.0.1:4200
bash install.sh

# 想让局域网里别的机器打开管理页：监听 0.0.0.0
bash install.sh --host 0.0.0.0

# 装到自己的目录 + 换端口
bash install.sh --prefix ~/autoloop --port 8420

# 顺便装成 systemd 服务、开机自启（要 root）
sudo bash install.sh --host 0.0.0.0 --systemd --user autoloop
```

安装脚本会打印 python 版本、解了几个 wheel、依赖自检结果、版本号和数据目录；
任何一步不对就红字退出，不会留下半装状态。

x86_64 版已在 Linux + Python 3.12.11 上完整跑通一遍：装 → 起 hub → `/v1/health` 返回 `0.22.61` → 管理页 200。
aarch64 版用的是同一套脚本、同一批 wheel（只有三个 C 加速包换成 aarch64 轮子），逻辑一致，但还没在真麒麟机上验过。

## 三、跑

```bash
/opt/autoloop/bin/autoloop up        # 前台跑；systemd 托管时不用手动起
/opt/autoloop/bin/autoloop status    # 看状态
/opt/autoloop/bin/autoloop stop      # 停
```

起了以后管理页在 `http://<本机IP>:4200/`，目标页 `/v3/`，软件工厂 `/factory/`。

加进 PATH 少敲字：

```bash
echo 'export PATH="/opt/autoloop/bin:$PATH"' >> ~/.bashrc && . ~/.bashrc
```

## 四、出问题先看这几处

| 现象 | 原因 / 处理 |
|---|---|
| `./install.sh: Permission denied` | U 盘 / `noexec` 挂载不认可执行位。用 `bash install.sh` 起手即可，或先 `chmod +x install.sh` |
| `没找到 python3` | 机器上没装 python3（>=3.9）。装一个系统包，或用 `--python /path/to/python3` 指定 |
| `Python 太旧` | 代码用了 `str.removesuffix`，必须 3.9 及以上；麒麟 V10 自带的 3.7.9 不行，要另装 3.9/3.10/3.11/3.12 |
| `这个包是 aarch64 版的` | 包和机器架构不匹配；换 `-linux-x86_64` 或 `-linux-aarch64` 的那个包 |
| `依赖自检失败` | 把打印的报错发我；通常是 wheel 和 Python 大版本不匹配（包按 3.12 打的，3.9 机器要用 `--py-version 3.9` 重打） |
| 管理页打不开 | 默认只监听 `127.0.0.1`；要远程访问得用 `--host 0.0.0.0`，并确认防火墙放开端口 |
| 装完 `autoloop` 找不到 | 启动器在 `<prefix>/bin/autoloop`，没进 PATH 就直接写全路径 |

## 五、升级

新版本同样是解压 + 装一遍，原地覆盖程序与依赖，数据目录（`~/.agent-autoloop`）不动：

```bash
bash install.sh --prefix /opt/autoloop     # 装完 systemctl restart autoloop
```

## 六、已经装过、想换成别的 Python

```bash
bash install.sh --prefix /opt/autoloop --python /usr/bin/python3.11
```

## 附：这个包是怎么打出来的

在能上网的机器上（Python 大版本要和目标机一致）：

```bash
python deploy/offline/make_bundle.py --py-version 3.12 --arch aarch64
```

脚本做三件事：把源码拷进 `app/`、用 `pip download --only-binary=:all:` 按目标架构把
`requirements.txt` 的 wheel 下到 `wheels/`、连同 `install.sh` 打成一个 zip。
20 个依赖是纯 Python（`py3-none-any`），另外 markupsafe / charset_normalizer / wrapt
三个带 C 加速，所以必须按架构取 `manylinux2014_aarch64` 或 `manylinux2014_x86_64` 的轮子。

