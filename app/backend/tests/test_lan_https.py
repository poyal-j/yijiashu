"""局域网 HTTPS：CA 证书下载与手机安装引导页（无需登录；公开证书/说明）。"""
from __future__ import annotations


def test_lan_ca_cert_download(client):
    r = client.get("/lan-ca.crt")
    assert r.status_code == 200, r.text
    assert r.headers["content-type"].startswith("application/x-x509-ca-cert")
    assert "attachment" in r.headers.get("content-disposition", "")
    assert "yijiashu-lan-ca.crt" in r.headers.get("content-disposition", "")
    assert r.content.startswith(b"-----BEGIN CERTIFICATE-----")
    assert b"END CERTIFICATE" in r.content
    assert r.headers.get("cache-control") == "no-store"


def test_lan_https_setup_page(client):
    r = client.get("/lan-https")
    assert r.status_code == 200, r.text
    assert r.headers["content-type"].startswith("text/html")
    body = r.text
    assert "局域网 HTTPS 接入" in body
    assert "下载 CA 证书" in body and "/lan-ca.crt" in body
    assert "CA 证书" in body and "证书信任设置" in body  # Android + iOS 指引
    assert "Yijiashu LAN CA" in body
    assert "https://testserver:8443" in body  # 按当前 Host 推导 HTTPS 入口
    assert "/lan-ca.crt" in body and "http://testserver:8000" in body
    assert r.headers.get("cache-control") == "no-store"
