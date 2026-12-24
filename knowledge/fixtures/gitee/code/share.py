def sign(pid, name, epoch, salt):
    """分享链接签名：HMAC(pid/name#epoch)，epoch 变化即老链接失效。"""
    raw = "%s/%s#%d" % (pid, name, epoch)
    return hmac.new(salt, raw.encode(), hashlib.sha256).hexdigest()[:16]


def revoke(pid, name):
    epoch = load_epoch(pid, name) + 1
    save_epoch(pid, name, epoch)
    return epoch
