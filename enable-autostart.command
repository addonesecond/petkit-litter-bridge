#!/bin/bash
# 把小佩猫砂盆桥接交给 launchd 托管：开机自启 + 崩溃自动重启
#
# 用法：双击本文件（会开一个终端窗口跑完），或在终端里执行 ./enable-autostart.command
#
# 为什么必须你自己点一下：WorkBuddy 这类沙箱环境里的进程没有权限向 launchd 注册服务，
# 会报 `Bootstrap failed: 5: Input/output error`。正常终端会话里没有这个限制。

set -u

LABEL="com.petkit.litter.bridge"
PLIST="$HOME/Library/LaunchAgents/$LABEL.plist"
PORT=8766
DIR="$(cd "$(dirname "$0")" && pwd)"
PYTHON="/usr/bin/python3"

pause_exit() {
    echo
    read -r -p "按回车关闭窗口..." _
    exit "${1:-0}"
}

write_plist() {
    mkdir -p "$HOME/Library/LaunchAgents"
    cat > "$PLIST" <<PLIST_EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
    <key>Label</key>
    <string>$LABEL</string>
    <key>ProgramArguments</key>
    <array>
        <string>$PYTHON</string>
        <string>$DIR/bridge.py</string>
    </array>
    <key>WorkingDirectory</key>
    <string>$DIR</string>
    <key>RunAtLoad</key>
    <true/>
    <key>KeepAlive</key>
    <true/>
    <key>ThrottleInterval</key>
    <integer>10</integer>
    <key>Umask</key>
    <integer>63</integer>
    <key>EnvironmentVariables</key>
    <dict>
        <key>PYTHONUNBUFFERED</key>
        <string>1</string>
    </dict>
    <key>StandardOutPath</key>
    <string>$DIR/launchd.out.log</string>
    <key>StandardErrorPath</key>
    <string>$DIR/launchd.err.log</string>
</dict>
</plist>
PLIST_EOF
}

echo "==> 1/4 检查环境"
[ -x "$PYTHON" ] || { echo "    找不到 $PYTHON"; pause_exit 1; }
if [ ! -f "$DIR/bridge.py" ]; then
    echo "    当前目录没有 bridge.py：$DIR"
    echo "    请把这个文件放到项目目录下再双击。"
    pause_exit 1
fi
if [ ! -f "$DIR/config.json" ]; then
    echo "    还没有 config.json，先跑一次 python3 bridge.py --setup 再来自启。"
    pause_exit 1
fi
echo "    项目目录：$DIR"

echo "==> 2/4 准备 launchd 配置"
if [ -f "$PLIST" ]; then
    OLD_DIR=$(/usr/libexec/PlistBuddy -c 'Print :WorkingDirectory' "$PLIST" 2>/dev/null)
    if [ -n "$OLD_DIR" ] && [ "$OLD_DIR" != "$DIR" ]; then
        echo "    已有配置指向：$OLD_DIR"
        echo "    当前目录是：  $DIR"
        read -r -p "    用当前目录覆盖？[y/N] " answer
        if [ "$answer" = "y" ] || [ "$answer" = "Y" ]; then
            write_plist
            echo "    已覆盖"
        else
            echo "    保留原配置，退出。"
            pause_exit 0
        fi
    else
        echo "    已有配置，路径一致，直接复用"
    fi
else
    write_plist
    echo "    已生成：$PLIST"
fi
if ! plutil -lint "$PLIST" >/dev/null 2>&1; then
    echo "    plist 语法有误："
    plutil -lint "$PLIST"
    pause_exit 1
fi

echo "==> 3/4 停掉手动实例并注册"
OLD_PIDS=$(lsof -ti tcp:$PORT 2>/dev/null)
if [ -n "$OLD_PIDS" ]; then
    # shellcheck disable=SC2086
    echo "$OLD_PIDS" | xargs kill 2>/dev/null
    echo "    已停止手动实例：$OLD_PIDS"
    sleep 2
else
    echo "    没有正在运行的手动实例"
fi

launchctl bootout "gui/$(id -u)/$LABEL" 2>/dev/null
if ! launchctl bootstrap "gui/$(id -u)" "$PLIST" 2>&1; then
    echo "    注册失败，把上面这行报错发我。"
    pause_exit 1
fi
sleep 4

echo "==> 4/4 验证"
if launchctl list | grep -q "$LABEL"; then
    echo "    已在 launchd 中：$(launchctl list | grep "$LABEL")"
else
    echo "    launchd 里查不到，注册没成功。"
    pause_exit 1
fi

if curl -s --max-time 6 "http://127.0.0.1:$PORT/api/status" >/dev/null 2>&1; then
    echo "    状态页正常：http://127.0.0.1:$PORT"
else
    echo "    状态页还没响应，可能正在连巴法云，等 10 秒刷新看看。"
fi

echo
echo "搞定。以后开机自动启动，进程意外退出也会被自动拉起。"
echo "  临时停掉：launchctl bootout gui/$(id -u)/$LABEL"
echo "  恢复启动：launchctl bootstrap gui/$(id -u) \"$PLIST\""
echo "  改了代码或配置：先 bootout 再 bootstrap，否则跑的还是旧进程。"
pause_exit 0
