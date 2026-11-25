"""Build backend/data/phytozome_orange1.1.tsv.gz: Phytozome orange1.1 IDs -> CISIN_ genes -> UniProt accessions.

Phytozome's Citrus sinensis v1.1 annotation (orange1.1g...m) and the CISIN_ gene names in our
database come from the same DOE-JGI submission (GenBank assembly GCA_000695605.1). Its GenBank
records list, for every protein (CDS): the CISIN_ locus tag, the GenBank protein ID (KDO...),
and the Phytozome transcript ID. UniProt maps the KDO protein IDs to UniProt accessions.

orange1.1g...m IDs are transcript IDs. Only one transcript per gene carries the gene's own
number, so the ID cannot be converted to a gene name by text rules; this table is needed.

Run once (downloads ~125 MB, takes a few minutes):  python backend/scripts/build_phytozome_map.py
Uses only the standard library.
"""
import csv
import gzip
import io
import re
import urllib.request
from pathlib import Path

GENBANK_URL = (
    "https://ftp.ncbi.nlm.nih.gov/genomes/all/GCA/000/695/605/GCA_000695605.1_Citrus_sinensis_v1.0/"
    "GCA_000695605.1_Citrus_sinensis_v1.0_genomic.gbff.gz"
)
UNIPROT_URL = (
    "https://rest.uniprot.org/uniprotkb/stream?compressed=true&format=tsv"
    "&fields=accession,xref_embl_full&query=proteome:UP000027120"
)
OUT = Path(__file__).resolve().parent.parent / "data" / "phytozome_orange1.1.tsv.gz"


def genbank_cds():
    """Yield (phytozome_id, locus_tag, protein_id) for every CDS in the GenBank flat file."""
    def parse(feature):
        text = " ".join(feature)
        locus = re.search(r'/locus_tag="([^"]+)"', text)
        protein = re.search(r'/protein_id="([^"]+)"', text)
        phytozome = re.search(r'/db_xref="Phytozome:([^"]+)"', text)
        if locus and protein and phytozome:
            # GenBank adds _split_N to transcripts cut at assembly gaps; Phytozome users never type it.
            return re.sub(r"_split.*$", "", phytozome[1]).lower(), locus[1], protein[1]

    with urllib.request.urlopen(GENBANK_URL) as response, gzip.open(response, "rt") as lines:
        feature = None  # qualifier lines of the CDS being read, or None outside a CDS
        for line in lines:
            if feature is not None and line.startswith(" " * 21):
                feature.append(line.strip())
                continue
            if feature is not None:  # any other line ends the current CDS (including the next CDS)
                row = parse(feature)
                if row:
                    yield row
            feature = [] if line.startswith("     CDS ") else None


def uniprot_accessions():
    """Map GenBank protein IDs (KDO...) to UniProt accessions."""
    with urllib.request.urlopen(UNIPROT_URL) as response:
        text = gzip.decompress(response.read()).decode()
    mapping = {}
    for row in csv.reader(io.StringIO(text), delimiter="\t"):
        for protein_id in re.findall(r"(KDO\d+\.\d+)", row[1]):
            mapping[protein_id] = row[0]
    return mapping


def main():
    to_uniprot = uniprot_accessions()
    rows = sorted({(pid, locus, to_uniprot.get(protein, "")) for pid, locus, protein in genbank_cds()})
    OUT.parent.mkdir(parents=True, exist_ok=True)
    with gzip.open(OUT, "wt") as out:
        out.write("phytozome_id\tcisin_gene\tuniprot_accession\n")
        out.writelines("\t".join(row) + "\n" for row in rows)
    print(f"{len(rows)} rows, {len({r[0] for r in rows})} Phytozome IDs -> {OUT}")


if __name__ == "__main__":
    main()
