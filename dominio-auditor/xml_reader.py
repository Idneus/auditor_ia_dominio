"""Leitor de XMLs (NF-e, NFC-e, NFS-e) na estrutura \\SERVIDOR_DOMINIO\\XML\\001_XML_ARQUIVO."""

from __future__ import annotations

import glob
import io
import os
import xml.etree.ElementTree as ET
import zipfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterable, Iterator

from config import XML_ROOT


@dataclass
class XmlSummary:
    folder_found: bool = False
    nfe_saidas: dict[str, dict] = field(default_factory=dict)
    nfce_saidas: dict[str, dict] = field(default_factory=dict)
    nfse_prestados: dict[str, dict] = field(default_factory=dict)
    canceladas_chaves: set[str] = field(default_factory=set)
    canceladas_numeros_nfse: set[str] = field(default_factory=set)
    parse_errors: int = 0


def _local_tag(tag: str) -> str:
    return tag.rsplit("}", 1)[-1] if "}" in tag else tag


def _find_first_text(root: ET.Element, tag_names: Iterable[str]) -> str | None:
    targets = set(tag_names)
    for elem in root.iter():
        if _local_tag(elem.tag) in targets and elem.text:
            val = elem.text.strip()
            if val:
                return val
    return None


def _find_all_texts(root: ET.Element, tag_name: str) -> list[str]:
    out: list[str] = []
    for elem in root.iter():
        if _local_tag(elem.tag) == tag_name and elem.text:
            val = elem.text.strip()
            if val:
                out.append(val)
    return out


def _company_comp_dirs(subpath: str, codi_emp: int, mmyyyy: str) -> list[Path]:
    base = XML_ROOT / subpath
    if not base.exists():
        return []
    prefix = f"{codi_emp}-"
    dirs: list[Path] = []
    try:
        for entry in os.scandir(base):
            if entry.is_dir() and entry.name.startswith(prefix):
                comp_dir = Path(entry.path) / mmyyyy
                if comp_dir.is_dir():
                    dirs.append(comp_dir)
    except OSError:
        return []
    return dirs


def _iter_xml_sources(comp_dir: Path, skip_44digit_stems: set[str] | None = None) -> Iterator[tuple[str, bytes]]:
    """Itera (nome_arquivo, xml_bytes) de arquivos .xml soltos e dentro de .zip na pasta."""
    for fp in glob.glob(str(comp_dir / "*.xml")):
        p = Path(fp)
        if skip_44digit_stems and len(p.stem) == 44 and p.stem.isdigit() and p.stem in skip_44digit_stems:
            continue
        try:
            yield p.name, p.read_bytes()
        except OSError:
            continue
    for zp in glob.glob(str(comp_dir / "*.zip")):
        try:
            with zipfile.ZipFile(zp) as zf:
                for name in zf.namelist():
                    if name.lower().endswith(".xml") and not name.endswith("/"):
                        stem = Path(name).stem
                        if skip_44digit_stems and len(stem) == 44 and stem.isdigit() and stem in skip_44digit_stems:
                            continue
                        yield os.path.basename(name), zf.read(name)
        except Exception:
            continue


def _parse_nfe_bytes(filename: str, data: bytes) -> dict | None:
    root = ET.fromstring(data)
    inf_nfe = None
    for elem in root.iter():
        if _local_tag(elem.tag) == "infNFe":
            inf_nfe = elem
            break
    if inf_nfe is None:
        return None

    chave = (inf_nfe.attrib.get("Id") or "").replace("NFe", "").strip()
    if not chave:
        chave = _find_first_text(root, ("chNFe",)) or ""

    numero = _find_first_text(inf_nfe, ("nNF",)) or ""
    modelo = _find_first_text(inf_nfe, ("mod",)) or ""
    tp_nf = _find_first_text(inf_nfe, ("tpNF",)) or ""
    vnf_raw = _find_first_text(inf_nfe, ("vNF",)) or "0"
    cfops = sorted(set(_find_all_texts(inf_nfe, "CFOP")))
    return {
        "chave": chave,
        "numero": numero,
        "modelo": modelo,
        "tp_nf": tp_nf,
        "valor": float(vnf_raw.replace(",", ".")),
        "cfops": cfops,
        "arquivo": filename,
    }


def _parse_nfe_file(path: str) -> dict | None:
    return _parse_nfe_bytes(os.path.basename(path), Path(path).read_bytes())


def _parse_nfse_bytes(filename: str, data: bytes) -> dict | None:
    root = ET.fromstring(data)
    numero = _find_first_text(root, ("nNFSe", "Numero")) or ""
    chave = ""
    for elem in root.iter():
        if _local_tag(elem.tag) == "infNFSe" and "Id" in elem.attrib:
            raw_id = elem.attrib["Id"].strip()
            chave = raw_id[3:] if raw_id.startswith("NFS") else raw_id
            break
    valor_raw = (
        _find_first_text(root, ("vServ", "vLiq", "ValorServicos", "ValorLiquidoNfse", "vBC"))
        or "0"
    )
    ctrib_nac = _find_first_text(root, ("cTribNac", "ItemListaServico")) or ""
    cnbs = _find_first_text(root, ("cNBS", "CodigoNbs")) or ""
    return {
        "chave": chave,
        "numero": numero,
        "valor": float(valor_raw.replace(",", ".")),
        "ctrib_nac": ctrib_nac,
        "cnbs": cnbs,
        "arquivo": filename,
    }


def _parse_nfse_file(path: str) -> dict | None:
    return _parse_nfse_bytes(os.path.basename(path), Path(path).read_bytes())


def _parse_cancelada_bytes(data: bytes) -> tuple[str | None, str | None]:
    root = ET.fromstring(data)
    chave = _find_first_text(root, ("chNFe", "chNFSe"))
    if not chave:
        for elem in root.iter():
            if _local_tag(elem.tag) in ("infNFe", "infNFSe") and "Id" in elem.attrib:
                chave = elem.attrib["Id"].replace("NFe", "").strip()
                break
    num_nfse = _find_first_text(root, ("nNFSe", "Numero"))
    return chave, num_nfse


def _parse_cancelada(path: str) -> tuple[str | None, str | None]:
    return _parse_cancelada_bytes(Path(path).read_bytes())


def read_company_xmls(codi_emp: int, competencia_yyyy_mm: str) -> XmlSummary:
    """Lê os XMLs (soltos ou em .zip) da empresa na competência YYYY-MM (pasta MMYYYY)."""
    year, month = competencia_yyyy_mm.split("-")
    mmyyyy = f"{month}{year}"
    summary = XmlSummary()

    for d in _company_comp_dirs(r"nfe\saidas", codi_emp, mmyyyy):
        summary.folder_found = True
        for fname, raw in _iter_xml_sources(d):
            try:
                parsed = _parse_nfe_bytes(fname, raw)
                if parsed and parsed["chave"]:
                    summary.nfe_saidas[parsed["chave"]] = parsed
            except Exception:
                summary.parse_errors += 1

    for d in _company_comp_dirs(r"nfce\saidas", codi_emp, mmyyyy):
        summary.folder_found = True
        for fname, raw in _iter_xml_sources(d):
            try:
                parsed = _parse_nfe_bytes(fname, raw)
                if parsed and parsed["chave"]:
                    summary.nfce_saidas[parsed["chave"]] = parsed
            except Exception:
                summary.parse_errors += 1

    for d in _company_comp_dirs(r"nfse\prestados", codi_emp, mmyyyy):
        summary.folder_found = True
        for fname, raw in _iter_xml_sources(d):
            try:
                parsed = _parse_nfse_bytes(fname, raw)
                if parsed and (parsed["chave"] or parsed["numero"]):
                    key = parsed["chave"] or parsed["numero"]
                    summary.nfse_prestados[key] = parsed
            except Exception:
                summary.parse_errors += 1

    for sub in (r"nfe\canceladas", r"nfce\canceladas", r"nfse\canceladas"):
        for d in _company_comp_dirs(sub, codi_emp, mmyyyy):
            summary.folder_found = True
            for _, raw in _iter_xml_sources(d):
                try:
                    chave, num_nfse = _parse_cancelada_bytes(raw)
                    if chave:
                        summary.canceladas_chaves.add(chave)
                    if num_nfse and "nfse" in sub:
                        summary.canceladas_numeros_nfse.add(num_nfse)
                except Exception:
                    summary.parse_errors += 1

    return summary


def read_teste_xmls_by_cnpj(emp_cnpj: str, teste_root: Path = Path(r"\\SERVIDOR\XML\teste")) -> XmlSummary:
    """Lê XMLs da pasta de teste (estrutura <EMPRESA>/Emitidas e <EMPRESA>/Eventos/Cancelamentos) filtrando pelo CNPJ."""
    summary = XmlSummary()
    if not teste_root.exists() or not emp_cnpj:
        return summary

    target_cnpj = "".join(ch for ch in emp_cnpj if ch.isdigit())
    for entry in os.scandir(teste_root):
        if not entry.is_dir():
            continue
        emit_dir = Path(entry.path) / "Emitidas"
        if emit_dir.is_dir():
            xml_files = glob.glob(str(emit_dir / "**" / "*.xml"), recursive=True)
            if xml_files:
                # Verifica CNPJ do emitente no primeiro arquivo da pasta
                try:
                    first_root = ET.parse(xml_files[0]).getroot()
                    emit_cnpj = ""
                    for el in first_root.iter():
                        if _local_tag(el.tag) in ("emit", "Prestador") or _local_tag(el.tag) == "CNPJ":
                            if _local_tag(el.tag) == "CNPJ" and el.text:
                                emit_cnpj = "".join(ch for ch in el.text if ch.isdigit())
                                break
                    if emit_cnpj != target_cnpj:
                        continue
                except Exception:
                    continue

                summary.folder_found = True
                for fp in xml_files:
                    try:
                        root = ET.parse(fp).getroot()
                        root_tag = _local_tag(root.tag)
                        if root_tag in ("nfeProc", "NFe"):
                            parsed = _parse_nfe_file(fp)
                            if parsed and parsed["chave"]:
                                if parsed["modelo"] == "65":
                                    summary.nfce_saidas[parsed["chave"]] = parsed
                                else:
                                    summary.nfe_saidas[parsed["chave"]] = parsed
                        else:
                            parsed = _parse_nfse_file(fp)
                            if parsed and (parsed["chave"] or parsed["numero"]):
                                key = parsed["chave"] or parsed["numero"]
                                summary.nfse_prestados[key] = parsed
                    except Exception:
                        summary.parse_errors += 1

        canc_dir = Path(entry.path) / "Eventos" / "Cancelamentos"
        if summary.folder_found and canc_dir.is_dir():
            for fp in glob.glob(str(canc_dir / "**" / "*.xml"), recursive=True):
                try:
                    chave, num_nfse = _parse_cancelada(fp)
                    if chave:
                        summary.canceladas_chaves.add(chave)
                    if num_nfse:
                        summary.canceladas_numeros_nfse.add(num_nfse)
                except Exception:
                    summary.parse_errors += 1

    return summary
