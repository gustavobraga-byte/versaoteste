"""Testes do compartilhamento via Google Drive e do recebimento (v0.7.13).

Tudo em diretórios temporários: nenhum arquivo real do Drive é tocado, não
há rede e nenhuma credencial é usada. O serviço do Drive é substituído por
um duplo nas chamadas `drive_share`/`drive_account` quando necessário.
"""

from __future__ import annotations

import hashlib
import json
import zipfile

import pytest

from pesquisai import share


@pytest.fixture()
def root(tmp_path, monkeypatch):
    base = tmp_path / "PesquisAI"
    (base / "outputs-x" / "sub").mkdir(parents=True)
    (base / "outputs-x" / "a.md").write_text("# Relatório X\nconteúdo\n", encoding="utf-8")
    (base / "outputs-x" / "sub" / "b.txt").write_text("tabela\n", encoding="utf-8")
    (base / "outputs-x" / "keys_store.json").write_text("{\"k\": 1}", encoding="utf-8")
    (base / "vault" / "research").mkdir(parents=True)
    (base / "vault" / "research" / "x.md").write_text(
        "---\ncreated_by: pesquisai\ntype: research\n---\n\n# Nota X\n\nprévia importante\n",
        encoding="utf-8",
    )
    (base / "vault" / ".obsidian").mkdir(parents=True)
    (base / "vault" / ".obsidian" / "app.json").write_text("{}", encoding="utf-8")
    (base / "config").mkdir(parents=True)
    (base / "config" / "prefs.json").write_text("{}", encoding="utf-8")
    monkeypatch.setattr(share, "root_dir", lambda: str(base))
    return base


def test_catalogo_lista_outputs_e_memorias_sem_vazar(root):
    outputs = share.list_outputs()
    paths = [row["path"] for row in outputs]
    assert "outputs-x/a.md" in paths
    assert "outputs-x/sub/b.txt" in paths
    assert not any("keys_store" in p for p in paths)

    memories = share.list_memories()
    by_path = {row["path"]: row for row in memories}
    assert "vault/research/x.md" in by_path
    assert by_path["vault/research/x.md"]["title"] == "Nota X"
    assert "prévia importante" in by_path["vault/research/x.md"]["preview"]
    assert not any(".obsidian" in p for p in by_path)


def test_create_package_monta_manifesto_e_zip(root):
    created = share.create_package(
        outputs=["outputs-x/a.md", "outputs-x/sub"],
        memories=["vault/research/x.md"],
        note="para você",
    )
    base = root / created["path"]
    manifest = json.loads((base / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["format"] == share.FORMAT
    assert manifest["note"] == "para você"
    assert (base / "outputs" / "outputs-x" / "a.md").is_file()
    assert (base / "outputs" / "outputs-x" / "sub" / "b.txt").is_file()
    assert (base / "memoria" / "research" / "x.md").is_file()
    assert (base / "pacote.zip").is_file()
    assert (base / "LEIA-ME.txt").is_file()

    entry = manifest["items"]["outputs"][0]
    data = (base / entry["path"]).read_bytes()
    assert hashlib.sha256(data).hexdigest() == entry["sha256"]
    assert not any("keys_store" in item["path"] for item in manifest["items"]["outputs"])


def test_create_package_recusa_travessia_e_fora_de_outputs(root):
    with pytest.raises(share.ShareError):
        share.create_package(outputs=["outputs-x/../../config/prefs.json"])
    with pytest.raises(share.ShareError):
        share.create_package(outputs=["config/prefs.json"])
    with pytest.raises(share.ShareError):
        share.create_package(memories=["vault/.obsidian/app.json"])
    with pytest.raises(share.ShareError):
        share.create_package(outputs=["outputs-x/a.md", "vault/research/x.md"])
    with pytest.raises(share.ShareError):
        share.create_package()  # nada selecionado


def test_create_package_recusa_arquivo_com_padrao_de_segredo(root):
    (root / "outputs-x" / "segredo.txt").write_text(
        "AIza" + "A" * 35, encoding="utf-8"
    )
    with pytest.raises(share.ShareError, match="Google"):
        share.create_package(outputs=["outputs-x/segredo.txt"])


def test_conversa_vira_markdown_com_ferramentas(root, monkeypatch):
    from pesquisai import webapi

    monkeypatch.setattr(webapi, "session", lambda sid: {"title": "Minha sessão"})
    monkeypatch.setattr(webapi, "messages", lambda sid, limit=500: [
        {"role": "user", "text": "pergunta", "created": 1700000000000},
        {"role": "assistant", "agent": "UFVAI", "text": "resposta",
         "reasoning": "pensei", "created": 1700000001000,
         "model": {"providerID": "opencode", "id": "big-pickle"},
         "tools": [{"name": "bash", "status": "completed",
                    "input": {"command": "ls"}, "output": "ok"}]},
    ])
    created = share.create_package(sid="ses_1", conversation=True)
    text = (root / created["path"] / "conversa" / "conversa.md").read_text(encoding="utf-8")
    assert "Minha sessão" in text
    assert "pergunta" in text and "resposta" in text
    assert "pensei" in text
    assert "bash" in text and "big-pickle" in text


def test_import_roundtrip_sem_sobrescrever(root, tmp_path, monkeypatch):
    created = share.create_package(
        outputs=["outputs-x/a.md"], memories=["vault/research/x.md"], note="oi",
    )
    zip_path = root / created["zip"]

    destiny = tmp_path / "PesquisAI-destino"
    (destiny / "vault" / "inbox").mkdir(parents=True)
    monkeypatch.setattr(share, "root_dir", lambda: str(destiny))

    result = share.import_package(str(zip_path), {"kind": "upload", "name": "pacote.zip"})
    assert result["ok"] is True
    assert result["imported"]["outputs"]
    assert result["imported"]["memories"]
    memoria = destiny / result["imported"]["memories"][0]
    text = memoria.read_text(encoding="utf-8")
    assert "created_by: pesquisai" in text
    assert "status: review" in text
    assert result["imported"]["memories"][0].startswith("vault/inbox/recebido-")

    # segunda importação do mesmo pacote: nunca sobrescreve
    first_content = memoria.read_text(encoding="utf-8")
    again = share.import_package(str(zip_path), {"kind": "upload"})
    assert again["imported"]["memories"][0] != result["imported"]["memories"][0]
    assert memoria.read_text(encoding="utf-8") == first_content


def test_import_recusa_zip_adulterado(root, tmp_path, monkeypatch):
    created = share.create_package(outputs=["outputs-x/a.md"])
    tampered = tmp_path / "adulterado.zip"
    with zipfile.ZipFile(root / created["zip"]) as zin, \
            zipfile.ZipFile(tampered, "w") as zout:
        for name in zin.namelist():
            data = zin.read(name)
            if name.endswith("a.md"):
                data = "conteúdo trocado".encode("utf-8")
            zout.writestr(name, data)
    destiny = tmp_path / "destino"
    destiny.mkdir()
    monkeypatch.setattr(share, "root_dir", lambda: str(destiny))
    with pytest.raises(share.ShareError, match="manifesto"):
        share.import_package(str(tampered))


def test_parse_drive_id():
    assert share.parse_drive_id(
        "https://drive.google.com/file/d/1AbCdefGHIJklmnopQRSTuvwxyz0123456/view?usp=sharing"
    ) == "1AbCdefGHIJklmnopQRSTuvwxyz0123456"
    assert share.parse_drive_id("1AbCdefGHIJklmnopQRSTuvwxyz0123456") == "1AbCdefGHIJklmnopQRSTuvwxyz0123456"
    with pytest.raises(share.ShareError):
        share.parse_drive_id("https://exemplo.com/abc")
    with pytest.raises(share.ShareError):
        share.parse_drive_id("")


def test_api_create_exige_escolha_de_visibilidade(root, monkeypatch):
    with pytest.raises(share.ShareError, match="como compartilhar"):
        share.api_create({"outputs": ["outputs-x/a.md"]})
    with pytest.raises(share.ShareError, match="e-mail"):
        share.api_create({
            "outputs": ["outputs-x/a.md"], "visibility": "email", "emails": [],
        })
    with pytest.raises(share.ShareError, match="inválido"):
        share.api_create({
            "outputs": ["outputs-x/a.md"], "visibility": "email",
            "emails": ["nao-e-email"],
        })
    with pytest.raises(share.ShareError, match="público"):
        share.api_create({
            "outputs": ["outputs-x/a.md"], "visibility": "anyone",
            "confirmPublic": False,
        })


def test_api_create_link_publico_e_por_email(root, monkeypatch):
    def fake_share(rel, visibility, emails=None):
        return {
            "ok": True, "folderId": "F1",
            "folderUrl": "https://drive.google.com/drive/folders/F1",
            "zipId": "Z1", "zipUrl": "https://drive.google.com/file/d/Z1/view",
            "applied": [visibility],
        }

    monkeypatch.setattr(share, "drive_share", fake_share)
    monkeypatch.setattr(share, "drive_account", lambda: "")

    anyone = share.api_create({
        "outputs": ["outputs-x/a.md"], "visibility": "anyone", "confirmPublic": True,
    })
    assert anyone["share"]["visibility"] == "anyone"
    assert anyone["share"]["zipUrl"].endswith("/view")
    side = json.loads(
        (root / anyone["package"]["path"] / "compartilhamento.json").read_text(encoding="utf-8")
    )
    assert side["visibility"] == "anyone"

    by_email = share.api_create({
        "outputs": ["outputs-x/a.md"], "visibility": "email",
        "emails": ["destinatario@ufv.br"],
    })
    assert by_email["share"]["emails"] == ["destinatario@ufv.br"]

    listing = share.api_list()
    assert len(listing["packages"]) == 2
    assert {row["visibility"] for row in listing["packages"]} == {"anyone", "email"}


def test_rotas_existem_nos_dois_servidores():
    from pathlib import Path

    repo = Path(__file__).resolve().parent.parent
    for name in ("pesquisai/webui_server.py", "gateway_webui_server.py"):
        src = (repo / name).read_text(encoding="utf-8")
        assert 'resource == "share"' in src, name
        assert 'sub == "catalog"' in src, name
        assert 'sub == "receive"' in src, name
        assert 'sub == "revoke"' in src, name
