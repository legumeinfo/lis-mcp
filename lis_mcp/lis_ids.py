"""The grammar of LIS identifiers, in one place.

A genome is <strain>.gnmN, an annotation <strain>.gnmN.annN, and a gene or contig puts the
species abbreviation before one of them and its own name after. The parts are looser than
they look: a genome can be a haplotype or a build (gnm1_hap2, gnmHiC_1), an annotation a
point release (ann1_6), and an abbreviation can hold a digit (glyd3). Modules that each
kept their own narrower pattern failed on such IDs in different ways.
"""
import re

ABBREV = r"[a-z][a-z0-9]{3,5}"
GENOME = r"[A-Za-z0-9_-]+\.gnm[A-Za-z0-9_]+"
ANN = r"ann\d[A-Za-z0-9_]*"

# A fully qualified gene ID. It carries the annotation's stem, not the collection's key.
QUALIFIED_GENE = re.compile(
    rf"^(?P<abbrev>{ABBREV})\.(?P<stem>{GENOME}\.{ANN})\.(?P<name>.+)$")
GENE_PREFIX = re.compile(rf"^{ABBREV}\.{GENOME}\.{ANN}\.")
# The assembly a full contig name starts with: <abbrev>.<strain>.gnmN.
CONTIG_GENOME = re.compile(rf"^({ABBREV}\.{GENOME})\.")
GENOME_STEM = re.compile(rf"^{GENOME}")
ABBREV_LEAD = re.compile(rf"^({ABBREV})\.(.+)$")
