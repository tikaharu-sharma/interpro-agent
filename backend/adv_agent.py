import hashlib

from langgraph.graph import StateGraph, START, END
from typing import Literal, TypedDict, Annotated, Optional
from langchain_core.messages import ToolMessage, AnyMessage, SystemMessage
from langchain_openai import ChatOpenAI
from dotenv import load_dotenv
from pydantic import BaseModel, Field
from sqlalchemy import Column, Table, create_engine, ForeignKey, String, Integer, text
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship, Session
import os
import requests
from pgvector.sqlalchemy import Vector
from sentence_transformers import SentenceTransformer
import subprocess
import json
import re
import gzip
from sqlalchemy import or_

from langchain_core.tools import tool
from langgraph.prebuilt import ToolRuntime
from langgraph.types import Command
from langgraph.graph.message import add_messages
from langgraph.prebuilt import ToolNode, tools_condition
from langgraph.checkpoint.memory import InMemorySaver
from typing_extensions import NotRequired
import tempfile
import shutil
from pathlib import Path
import xml.etree.ElementTree as ET


embedding_model = SentenceTransformer("sentence-transformers/all-MiniLM-L6-v2")

load_dotenv()
database_url = os.getenv("DATABASE_URL")
blast_server = os.getenv("BLAST_SERVER")


engine = create_engine(database_url)

class Base(DeclarativeBase):
    pass

class GoTerms(Base):
    __tablename__ = "go_terms"

    id: Mapped[str] = mapped_column(String, primary_key=True)
    name: Mapped[str] = mapped_column(String)
    category: Mapped[str] = mapped_column(String)
    entities: Mapped[list["Entity"]] = relationship(secondary="entity_to_go_term_map",back_populates="go_terms")
    proteins: Mapped[list["Protein"]] = relationship(secondary="protein_to_go_term_map",back_populates="go_terms")
    embedding = mapped_column(Vector(384))
    
class Literature(Base):
    __tablename__ = "literature"

    id: Mapped[str] = mapped_column(String, primary_key=True)
    title: Mapped[str] = mapped_column(String)
    url: Mapped[Optional[str]] = mapped_column(String,nullable=True)
    entities: Mapped[list["Entity"]] = relationship(secondary="entity_to_literature_map",back_populates="literatures")

class Entity(Base):
    __tablename__ = "entity"

    accession: Mapped[str] = mapped_column(String, primary_key=True)
    type: Mapped[str] = mapped_column(String)
    name: Mapped[str] = mapped_column(String)
    description: Mapped[Optional[str]] = mapped_column(String,nullable=True)
    go_terms: Mapped[list[GoTerms]] = relationship(secondary="entity_to_go_term_map",back_populates="entities")
    literatures: Mapped[list[Literature]] = relationship(secondary="entity_to_literature_map",back_populates="entities")
    proteins: Mapped[list["Protein"]] = relationship(secondary="protein_to_entity_map",back_populates="entities")

class Organism(Base):
    __tablename__ = "organism"

    taxon_id: Mapped[str] = mapped_column(String,primary_key=True)
    scientific_name: Mapped[str] = mapped_column(String)
    full_name: Mapped[str] = mapped_column(String)
    proteins: Mapped[list["Protein"]] = relationship(back_populates="organism")

class Protein(Base):
    __tablename__ = "protein"

    accession: Mapped[str] = mapped_column(String,primary_key=True)
    taxon_id: Mapped[str] = mapped_column(ForeignKey("organism.taxon_id"))
    name: Mapped[Optional[str]] = mapped_column(String,nullable=True)
    description: Mapped[Optional[str]] = mapped_column(String,nullable=True)
    length: Mapped[Optional[int]] = mapped_column(Integer)
    sequence: Mapped[Optional[str]] = mapped_column(String)
    proteome: Mapped[Optional[str]] = mapped_column(String,nullable=True)
    gene: Mapped[Optional[str]] = mapped_column(String)
    go_terms: Mapped[list[GoTerms]] = relationship(secondary="protein_to_go_term_map",back_populates="proteins")
    entities: Mapped[list[Entity]] = relationship(secondary="protein_to_entity_map",back_populates="proteins")
    organism: Mapped[Organism] = relationship(back_populates="proteins")


entity_to_go_term_map = Table(
    "entity_to_go_term_map",
    Base.metadata,
    Column("entity_accession", ForeignKey("entity.accession"), primary_key=True),
    Column("go_id", ForeignKey("go_terms.id"), primary_key=True)
)

entity_to_literature_map = Table(
    "entity_to_literature_map",
    Base.metadata,
    Column("entity_accession", ForeignKey("entity.accession"), primary_key=True),
    Column("literature_id", ForeignKey("literature.id"), primary_key=True)
)

protein_to_go_term_map = Table(
    "protein_to_go_term_map",
    Base.metadata,
    Column("protein_accession", ForeignKey("protein.accession"), primary_key=True),
    Column("go_id", ForeignKey("go_terms.id"), primary_key=True)
)

protein_to_entity_map = Table(
    "protein_to_entity_map",
    Base.metadata,
    Column("protein_accession", ForeignKey("protein.accession"), primary_key=True),
    Column("entity_accession", ForeignKey("entity.accession"), primary_key=True)
)


def merge_by_key(key: str):
    def merge(existing: list, incoming: list | None) -> list:
        if incoming is None:
            return []
        merged = {item[key]: item for item in existing}

        for item in incoming:
            merged[item[key]] = item

        return list(merged.values())

    return merge


merge_proteins = merge_by_key("accession")
merge_go_terms = merge_by_key("id")
merge_entities = merge_by_key("accession")

class ProteinState(TypedDict):
    accession: str
    taxon_id: str
    name: str
    description: str
    length: str
    sequence: str
    proteome: str
    gene: str
    go_terms: list[str]
    go_term_names: dict[str, str]
    entity_names: dict[str, str]
    entities: list[str]

class ProteinSummaryState(TypedDict):
    accession: str
    name: str
    description: str

class BlastHspState(TypedDict):
    bit_score: float
    score: float
    evalue: float
    identity: float
    positive: float
    query_from: int
    query_to: int
    hit_from: int
    hit_to: int
    align_length: int
    gaps: int
    query_sequence: str
    hit_sequence: str
    midline: str

class BlastHitState(TypedDict):
    accession: str
    length: int
    hsps: list[BlastHspState]

class GoTermState(TypedDict):
    id: str
    name: str
    category: str
    proteins: list[ProteinSummaryState]

class LiteratureState(TypedDict):
    id: str
    title: str
    url: str

class EntityState(TypedDict):
    accession: str
    type: str
    name: str
    description: str
    literatures: list[LiteratureState]
    proteins: list[ProteinSummaryState]

class InputQueryState(TypedDict):
    accession: Optional[str]
    gene: Optional[str]
    sequence: Optional[str]
    go_terms: Optional[list[str]]
    go_term_function: Optional[str]
    entity_accession: Optional[str]

class GraphState(TypedDict):
    query: str
    inputs: NotRequired[InputQueryState]
    query_protein: NotRequired[ProteinState]
    proteins: Annotated[list[ProteinState],merge_proteins]
    go_terms: Annotated[list[GoTermState],merge_go_terms]
    blast_result: NotRequired[list[BlastHitState]]
    entities: Annotated[list[EntityState],merge_entities]
    tool_node: str
    messages: Annotated[list[AnyMessage], add_messages]
    ortholog_results: NotRequired[list[dict]]

def serialize_protein(protein: Protein) -> ProteinState:
    return {
        "accession": protein.accession,
        "taxon_id": protein.taxon_id,
        "name": protein.name or "",
        "description": protein.description or "",
        "length": str(protein.length) if protein.length is not None else "",
        "sequence": protein.sequence or "",
        "proteome": protein.proteome or "",
        "gene": protein.gene or "",
        "go_terms": [
            go_term.id for go_term in protein.go_terms
        ],
        "go_term_names": {
            go_term.id: go_term.name for go_term in protein.go_terms
        },
        "entities": [
            entity.accession for entity in protein.entities
        ],
        "entity_names": {
            entity.accession: entity.name for entity in protein.entities
        }
    }

def serialize_go_term(go_term: GoTerms) -> GoTermState:
    return {
        "id": go_term.id,
        "name": go_term.name,
        "category": go_term.category,
        "proteins": [
            {
                "accession": protein.accession,
                "name": protein.name or "",
                "description": protein.description or "",
            }
            for protein in go_term.proteins[:10]
        ]
    }

def serialize_entity(entity: Entity) -> EntityState:
    return {
        "accession": entity.accession,
        "type": entity.type,
        "name": entity.name,
        "description": entity.description or "",
        "literatures": [
            {
                "id": literature.id,
                "title": literature.title,
                "url": literature.url or ""
            }
            for literature in entity.literatures
        ],
        "proteins": [
            {
                "accession": protein.accession,
                "name": protein.name or "",
                "description": protein.description or "",
            }
            for protein in entity.proteins[:10]
        ]
    }

@tool
def get_protein(accession: str, runtime: ToolRuntime) -> Command:
    """
    Retrieve detailed information about a protein using its accession number.

    Use this tool when the user asks for information about a specific protein,
    including its name, gene, sequence, organism, GO annotations, or
    associated biological entities.

    Args:
        accession: Unique accession number identifying the protein.

    The retrieved protein is stored in GraphState.query_protein.
    """

    with Session(engine) as session:
        protein = session.query(Protein).filter(Protein.accession == accession).first()
        if protein is None:
            return Command(
                update={
                    "messages": [
                        ToolMessage(
                            content=f"Protein {accession} not found.",
                            tool_call_id=runtime.tool_call_id
                        )
                    ]
                }
            )
        protein_data = serialize_protein(protein)
        
    return Command(
        update={
            "query_protein": protein_data,
            "messages": [
                ToolMessage(
                    content=f"Successfully loaded protein {accession}.",
                    tool_call_id=runtime.tool_call_id
                )
            ]
        }
    )


# Phytozome Citrus sinensis v1.1 IDs (orange1.1g000195m, also with suffixes like .g or .1)
# map 1:1 to the CISIN_ gene names stored in protein.gene (CISIN_1g000195mg).
# Phytozome Citrus sinensis v1.1 transcript IDs (orange1.1g000195m), also written with a suffix such as .g or .1.
PHYTOZOME_CITRUS_ID = re.compile(r"\b(orange1\.1g\d+m)\b(?:\.\w+)*", re.IGNORECASE)
PHYTOZOME_MAP_PATH = Path(__file__).parent / "data" / "phytozome_orange1.1.tsv.gz"


def _load_phytozome_map() -> dict[str, dict[str, set[str]]]:
    """orange1.1 ID -> {"genes": CISIN_ gene names, "accessions": UniProt accessions of that exact transcript}.
    Built by scripts/build_phytozome_map.py. The ID number usually differs from the gene's, so no text rule works."""
    mapping = {}
    with gzip.open(PHYTOZOME_MAP_PATH, "rt") as f:
        next(f)  # header
        for line in f:
            phytozome_id, gene, accession = line.rstrip("\n").split("\t")
            entry = mapping.setdefault(phytozome_id, {"genes": set(), "accessions": set()})
            entry["genes"].add(gene)
            if accession:
                entry["accessions"].add(accession)
    return mapping


PHYTOZOME_MAP = _load_phytozome_map()

@tool
def search_proteins(query: str, runtime: ToolRuntime, limit: int = 20, taxon_id: str | None = None) -> Command:
    """
    Search proteins using their gene name, protein name, or description.

    Phytozome Citrus IDs (e.g. orange1.1g000195m or orange1.1g000195m.g) are
    accepted as the query: pass the ID itself. It is mapped to its CISIN_ gene,
    and all proteins of that gene are returned.

    Use this tool for text-based searches, such as finding proteins
    whose names or descriptions contain 'kinase'.

    Do not use for GO functional annotation searches.
    Use GO term search tools for biological function queries.

    Args:
        query: Search keyword or phrase.
        limit: Maximum number of proteins to return.
        taxon_id: Optional NCBI taxon ID to restrict results to one organism: "3702" for Arabidopsis thaliana, "2711" for Citrus sinensis. Always set this when the user names an organism.
    """

    if not query.strip():
        raise ValueError("Search query cannot be empty.")
    
    limit = max(1, min(limit, 100))

    phytozome_match = PHYTOZOME_CITRUS_ID.search(query)
    phytozome_id = phytozome_match[1].lower() if phytozome_match else None
    phytozome = PHYTOZOME_MAP.get(phytozome_id, {"genes": set(), "accessions": set()})

    with Session(engine) as session:
        if phytozome_id:
            protein_query = session.query(Protein).filter(Protein.gene.in_(phytozome["genes"]))
            # The protein of the exact transcript asked about first, then the gene's other proteins.
            order = (Protein.accession.in_(phytozome["accessions"]).desc(), Protein.accession)
        else:
            protein_query = session.query(Protein).filter(
                or_(
                    Protein.name.ilike(f"%{query}%"),
                    Protein.gene.ilike(f"%{query}%"),
                    Protein.description.ilike(f"%{query}%")
                )
            )
            order = (Protein.accession,)
        if taxon_id:
            protein_query = protein_query.filter(Protein.taxon_id == taxon_id)

        total = protein_query.count()
        proteins = protein_query.order_by(*order).limit(limit).all()
        protein_data = [serialize_protein(protein) for protein in proteins]

    if not phytozome_id:
        summary = f"Found {total} proteins matching '{query}'"
    elif not phytozome["genes"]:
        summary = (f"'{phytozome_id}' is not in the Phytozome orange1.1 -> CISIN gene mapping, so it cannot be "
                   f"matched to database proteins. Do not claim the gene is absent from the database")
    else:
        exact = sorted(phytozome["accessions"])
        summary = (f"Phytozome ID '{phytozome_id}' belongs to gene {', '.join(sorted(phytozome['genes']))} "
                   f"(orange1.1 -> CISIN mapping from the JGI GenBank submission). Found {total} proteins for this gene"
                   + (f"; the protein of this exact transcript is {', '.join(exact)} (listed first)" if exact else ""))

    return Command(
        update={
            "proteins": protein_data,
            "messages": [
                ToolMessage(
                    content=(
                        summary
                        + (f". Only the first {len(protein_data)} are returned (limit={limit}): tell the user there are {total} in total, "
                           f"or call again with a higher limit (max 100) if they need all of them" if total > len(protein_data) else "")
                        + "."
                    ),
                    tool_call_id=runtime.tool_call_id
                )
            ]
        }
    )

@tool
def get_go_term(go_id: str, runtime: ToolRuntime) -> Command:
    """
    Retrieve a GO term using its unique GO identifier.

    Use this tool when the user asks for information about a
    specific GO term, including its name, category, and
    directly associated proteins.

    Args:
        go_id: GO term identifier, such as GO:0004672.

    Stores the retrieved GO term in GraphState.go_terms.
    """

    with Session(engine) as session:
        go_term = session.query(GoTerms).filter(GoTerms.id == go_id).first()

        if go_term is None:
            return Command(
                update={
                    "messages": [
                        ToolMessage(
                            content=f"GO term {go_id} not found.",
                            tool_call_id=runtime.tool_call_id
                        )
                    ]
                }
            )

        go_term_data = serialize_go_term(go_term)

    return Command(
        update={
            "go_terms": [go_term_data],
            "messages": [
                ToolMessage(
                    content=f"Successfully retrieved GO term {go_id}.",
                    tool_call_id=runtime.tool_call_id
                )
            ]
        }
    )

def generate_embedding(text: str) -> list[float]:
    return embedding_model.encode(text, normalize_embeddings=True).tolist()

@tool
def search_go_terms(query: str, runtime: ToolRuntime, limit: int = 10, similarity_threshold: float = 0.65) -> Command:
    """
    Search Gene Ontology (GO) terms using text matching
    and semantic vector similarity.

    Use this tool when the researcher describes a biological
    function or process without providing an exact GO ID.

    Examples:
    - kinase activity
    - plant immunity
    - photosynthesis
    - response to oxidative stress

    Args:
        query: Biological function or process to search for.
        limit: Maximum number of matching GO terms.
        similarity_threshold: Minimum cosine similarity
            for semantic matches, between 0 and 1.

    Stores matching GO terms in GraphState.go_terms.
    """

    if not query.strip():
        raise ValueError("Search query cannot be empty.")

    limit = max(1, min(limit, 50))
    query_embedding = generate_embedding(query)

    with Session(engine) as session:

        cosine_distance = GoTerms.embedding.cosine_distance(query_embedding)

        go_terms = (
            session.query(GoTerms)
            .filter(GoTerms.embedding.isnot(None))
            .filter(or_(
                GoTerms.name.ilike(f"%{query}%"),
                cosine_distance <= 1 - similarity_threshold
            ))
            .order_by(cosine_distance)
            .limit(limit)
            .all()  
        )

        go_term_data = [
            serialize_go_term(go_term)
            for go_term in go_terms
        ]

    return Command(
        update={
            "go_terms": go_term_data,
            "messages": [
                ToolMessage(
                    content=(
                        f"Found {len(go_term_data)} GO terms "
                        f"related to '{query}'. "
                        f"GO IDs: {[go['id'] for go in go_term_data]}"
                    ),
                    tool_call_id=runtime.tool_call_id
                )
            ]
        }
    )

@tool
def get_go_terms_for_protein(accession: str, runtime: ToolRuntime) -> Command:
    """
    Retrieve all GO terms directly associated with a protein.

    Use this tool when the researcher asks about the
    biological processes, molecular functions, or cellular
    components associated with a specific protein.

    Args:
        accession: Unique accession number of the protein.

    Stores the retrieved GO terms in GraphState.go_terms.
    """

    with Session(engine) as session:

        protein = (session.query(Protein).filter(Protein.accession == accession).first())

        if protein is None:
            return Command(
                update={
                    "go_terms": [],
                    "messages": [
                        ToolMessage(
                            content=f"Protein {accession} not found.",
                            tool_call_id=runtime.tool_call_id
                        )
                    ]
                }
            )

        go_term_data = [
            serialize_go_term(go_term)
            for go_term in protein.go_terms
        ]

    return Command(
        update={
            "go_terms": go_term_data,
            "messages": [
                ToolMessage(
                    content=(
                        f"Retrieved {len(go_term_data)} GO terms "
                        f"associated with protein {accession}. "
                        f"GO IDs: {[go['id'] for go in go_term_data]}"
                    ),
                    tool_call_id=runtime.tool_call_id
                )
            ]
        }
    )

@tool
def get_proteins_for_go_term(go_id: str, runtime: ToolRuntime, limit: int = 50, taxon_id: str | None = None) -> Command:
    """
    Retrieve proteins directly associated with a GO term.

    Use this tool when the researcher asks for proteins
    associated with a specific GO identifier.

    Examples:
    - Find proteins associated with GO:0004672.
    - Find Citrus sinensis proteins associated with GO:0004672.

    Args:
        go_id: Unique GO identifier, such as GO:0004672.
        limit: Maximum number of proteins to retrieve (1-100).
        taxon_id: Optional NCBI taxon ID to restrict results to one organism: "3702" for Arabidopsis thaliana, "2711" for
                   Citrus sinensis. Always set this when the user names an organism.

    Stores the retrieved proteins in GraphState.proteins.
    """

    limit = max(1, min(limit, 100))

    with Session(engine) as session:
        go_term = session.query(GoTerms).filter(GoTerms.id == go_id).first()

        if go_term is None:
            return Command(
                update={
                    "proteins": [],
                    "messages": [
                        ToolMessage(
                            content=f"GO term {go_id} not found.",
                            tool_call_id=runtime.tool_call_id
                        )
                    ]
                }
            )

        protein_query = session.query(Protein).filter(Protein.go_terms.any(GoTerms.id == go_id))
        if taxon_id:
            protein_query = protein_query.filter(Protein.taxon_id == taxon_id)
        proteins = protein_query.order_by(Protein.accession).limit(limit).all()
        protein_data = [serialize_protein(protein) for protein in proteins]

    return Command(
        update={
            "proteins": protein_data,
            "messages": [
                ToolMessage(
                    content=(
                        f"Retrieved {len(protein_data)} proteins "
                        f"associated with GO term {go_id}"
                    ),
                    tool_call_id=runtime.tool_call_id
                )
            ]
        }
    )

@tool
def get_entity(accession: str, runtime: ToolRuntime) -> Command:
    """
    Retrieve detailed information about a specific biological
    entity using its accession number.

    Use this tool when the researcher asks about an entity's
    name, type, description, associated proteins, or literature.

    Args:
        accession: Unique entity accession, such as IPR000719.

    Stores the retrieved entity in GraphState.entities.
    """

    with Session(engine) as session:
        entity = session.query(Entity).filter(Entity.accession == accession).first()

        if entity is None:
            return Command(
                update={
                    "messages": [
                        ToolMessage(
                            content=f"Entity {accession} not found.",
                            tool_call_id=runtime.tool_call_id
                        )
                    ]
                }
            )

        entity_data = serialize_entity(entity)

    return Command(
        update={
            "entities": [entity_data],
            "messages": [
                ToolMessage(
                    content=f"Successfully retrieved entity {accession}.",
                    tool_call_id=runtime.tool_call_id
                )
            ]
        }
    )


@tool
def search_entities(query: str, runtime: ToolRuntime, entity_type: str | None = None,limit: int = 20) -> Command:
    """
    Search biological entities by name or description.

    Use this tool when the researcher wants to find entities
    related to a biological concept but does not know their
    exact accession number.

    Optionally filter by entity type.

    Examples:
    - Find entities related to protein kinase domains.
    - Search entities associated with DNA binding.
    - Find domains related to phosphorylation.

    Args:
        query: Search phrase for entity names or descriptions.
        entity_type: Optional entity type, such as 'domain'.
        limit: Maximum number of matching entities (1-100).

    Stores matching entities in GraphState.entities.
    """
    limit = max(1, min(limit, 100))

    if not query.strip():
        raise ValueError("Search query cannot be empty.")

    with Session(engine) as session:
        entity_query = session.query(Entity).filter(or_(Entity.name.ilike(f"%{query}%"),Entity.description.ilike(f"%{query}%")))

        if entity_type is not None:
            entity_query = entity_query.filter(Entity.type == entity_type)

        entities = entity_query.order_by(Entity.accession).limit(limit).all()
        entity_data = [serialize_entity(entity) for entity in entities]

    return Command(
        update={
            "entities": entity_data,
            "messages": [
                ToolMessage(
                    content=(
                        f"Found {len(entity_data)} entities "
                        f"matching '{query}'."
                    ),
                    tool_call_id=runtime.tool_call_id
                )
            ]
        }
    )

@tool
def get_entities_for_protein(accession: str, runtime: ToolRuntime) -> Command:
    """
    Retrieve all biological entities directly associated
    with a specific protein.

    Use this tool when the researcher asks about domains,
    families, or other entities linked to a protein.

    Args:
        accession: Unique accession number of the protein.

    Stores the retrieved entities in GraphState.entities.
    """

    with Session(engine) as session:
        protein = session.query(Protein).filter(Protein.accession == accession).first()

        if protein is None:
            return Command(
                update={
                    "entities": [],
                    "messages": [
                        ToolMessage(
                            content=f"Protein {accession} not found.",
                            tool_call_id=runtime.tool_call_id
                        )
                    ]
                }
            )

        entity_data = [serialize_entity(entity) for entity in protein.entities]

    return Command(
        update={
            "entities": entity_data,
            "messages": [
                ToolMessage(
                    content=(
                        f"Retrieved {len(entity_data)} entities "
                        f"associated with protein {accession}. "
                    ),
                    tool_call_id=runtime.tool_call_id
                )
            ]
        }
    )


@tool
def get_proteins_for_entity(entity_accession: str, runtime: ToolRuntime, limit: int = 50, taxon_id: str | None = None) -> Command:
    """
    Retrieve proteins directly associated with a specific
    biological entity.

    Use this tool when the researcher asks for proteins
    associated with an entity, such as an InterPro domain,
    protein family, or another annotated biological entity.


    Examples:
    - Find proteins associated with entity IPR000719.
    - Find Citrus sinensis proteins linked to IPR000719.

    Args:
        entity_accession: Unique accession of the entity.
        limit: Maximum number of proteins to retrieve (1-100).
        taxon_id: Optional NCBI taxon ID to restrict results to one organism: "3702" for Arabidopsis thaliana, "2711" for Citrus sinensis. Always set this when the user names an organism.

    Stores retrieved proteins in GraphState.proteins.
    """

    limit = max(1, min(limit, 100))

    with Session(engine) as session:
        entity = session.query(Entity).filter(Entity.accession == entity_accession).first()

        if entity is None:
            return Command(
                update={
                    "proteins": [],
                    "messages": [
                        ToolMessage(
                            content=(
                                f"Entity {entity_accession} not found."
                            ),
                            tool_call_id=runtime.tool_call_id
                        )
                    ]
                }
            )

        protein_query = session.query(Protein).filter(Protein.entities.any(Entity.accession == entity_accession))
        if taxon_id:
            protein_query = protein_query.filter(Protein.taxon_id == taxon_id)
        proteins = protein_query.order_by(Protein.accession).limit(limit).all()
        protein_data = [serialize_protein(protein) for protein in proteins]

    return Command(
        update={
            "proteins": protein_data,
            "messages": [
                ToolMessage(
                    content=(
                        f"Retrieved {len(protein_data)} proteins "
                        f"associated with entity {entity_accession}"
                    ),
                    tool_call_id=runtime.tool_call_id
                )
            ]
        }
    )


def _write_protein_fasta(proteins, fasta_path):
    """Write database protein sequences to a local FASTA file."""
    count = 0

    with open(fasta_path, "w") as handle:
        for protein in proteins:
            sequence = (protein.sequence or "").upper()
            sequence = "".join(sequence.split())

            if not sequence or not protein.accession:
                continue

            handle.write(f">{protein.accession}\n")
            for i in range(0, len(sequence), 60):
                handle.write(sequence[i:i + 60] + "\n")

            count += 1

    if count == 0:
        raise ValueError("No protein sequences available for BLAST.")

    return count


def _make_blast_database(fasta_path, db_prefix):
    """Build a local protein database using BLAST+."""
    subprocess.run(
        [
            "makeblastdb",
            "-in", str(fasta_path),
            "-dbtype", "prot",
            "-out", str(db_prefix),
        ],
        check=True,
        capture_output=True,
        text=True,
        timeout=600,
    )


def _run_local_blast(query_fasta, db_prefix, limit=10):
    """
    Return local BLASTP hits with identity, coverage,
    E-value, and bit score.
    """
    result = subprocess.run(
        [
            "blastp",
            "-query", str(query_fasta),
            "-db", str(db_prefix),
            "-outfmt",
            "6 qseqid sseqid pident length qlen slen evalue bitscore qstart qend sstart send",
            "-max_hsps", "1",
            "-max_target_seqs", str(limit),
            "-evalue", "10",
            "-num_threads", "2",
        ],
        check=True,
        capture_output=True,
        text=True,
        timeout=600,
    )

    hits = []

    for line in result.stdout.splitlines():
        fields = line.split("\t")

        if len(fields) != 12:
            continue

        query_id, subject_id = fields[0], fields[1]
        identity = float(fields[2])
        query_length = int(fields[4])
        subject_length = int(fields[5])
        evalue = float(fields[6])
        bitscore = float(fields[7])
        query_span = int(fields[9]) - int(fields[8]) + 1
        subject_span = int(fields[11]) - int(fields[10]) + 1

        hits.append({
            "query_accession": query_id,
            "accession": subject_id,
            "identity_percent": round(identity, 2),
            "query_coverage_percent": round(
                100 * query_span / query_length, 2
            ) if query_length else 0.0,
            "subject_coverage_percent": round(
                100 * subject_span / subject_length, 2
            ) if subject_length else 0.0,
            "evalue": evalue,
            "bit_score": bitscore,
        })

    return hits


@tool
def analyze_orthologs(
    accession: str,
    target_taxon_id: str,
    runtime: ToolRuntime,
    limit: int = 10,
) -> Command:
    """
    Identify candidate orthologs for a protein in another
    organism using local BLASTP and reciprocal best hits.

    accession:
        Accession of the source protein in the local database.

    target_taxon_id:
        Taxonomy ID of the target organism already stored
        in the local organism table.

    limit:
        Number of top BLAST candidates to evaluate, from 1 to 50.

    No external APIs are used.
    """
    limit = max(1, min(limit, 50))

    if not shutil.which("blastp") or not shutil.which("makeblastdb"):
        raise RuntimeError(
            "BLAST+ is not installed or is missing from PATH. "
            "Install blastp and makeblastdb locally."
        )

    # Load both proteomes from the existing PostgreSQL database.
    with Session(engine) as session:
        source = (
            session.query(Protein)
            .filter(Protein.accession == accession)
            .first()
        )

        if source is None:
            raise ValueError(
                f"Source protein {accession} was not found."
            )

        if not source.sequence:
            raise ValueError(
                f"Protein {accession} has no stored sequence."
            )

        if source.taxon_id == target_taxon_id:
            raise ValueError(
                "Choose a target organism different from the source."
            )

        source_taxon_id = source.taxon_id
        source_sequence = source.sequence
        source_name = (
            session.query(Organism)
            .filter(Organism.taxon_id == source_taxon_id)
            .first()
        )

        target_organism = (
            session.query(Organism)
            .filter(Organism.taxon_id == target_taxon_id)
            .first()
        )

        if target_organism is None:
            raise ValueError(
                f"Target organism {target_taxon_id} is not in the database."
            )

        source_proteins = (
            session.query(Protein)
            .filter(Protein.taxon_id == source_taxon_id)
            .filter(Protein.sequence.isnot(None))
            .all()
        )

        target_proteins = (
            session.query(Protein)
            .filter(Protein.taxon_id == target_taxon_id)
            .filter(Protein.sequence.isnot(None))
            .all()
        )

        # Copy the ORM data needed after closing the session.
        source_rows = [
            (p.accession, p.sequence)
            for p in source_proteins
            if p.sequence
        ]
        target_rows = [
            (p.accession, p.sequence)
            for p in target_proteins
            if p.sequence
        ]

        source_organism_name = (
            source_name.scientific_name if source_name else source_taxon_id
        )
        target_organism_name = target_organism.scientific_name

    if not source_rows or not target_rows:
        raise ValueError(
            "A source or target proteome has no stored sequences."
        )

    # Use isolated temporary files. Nothing is uploaded externally.
    with tempfile.TemporaryDirectory(prefix="ortholog_analysis_") as tmp:
        workdir = Path(tmp)

        source_fasta = workdir / "source.fasta"
        target_fasta = workdir / "target.fasta"
        query_fasta = workdir / "query.fasta"
        candidate_fasta = workdir / "candidate.fasta"

        # Create FASTA files from the locally stored proteomes.
        _write_protein_fasta(
            [
                type("ProteinRecord", (), {
                    "accession": acc, "sequence": seq
                })()
                for acc, seq in source_rows
            ],
            source_fasta,
        )

        _write_protein_fasta(
            [
                type("ProteinRecord", (), {
                    "accession": acc, "sequence": seq
                })()
                for acc, seq in target_rows
            ],
            target_fasta,
        )

        source_db = workdir / "source_db"
        target_db = workdir / "target_db"

        _make_blast_database(source_fasta, source_db)
        _make_blast_database(target_fasta, target_db)

        # Forward search: source protein against target proteome.
        with open(query_fasta, "w") as handle:
            handle.write(f">{accession}\n{source_sequence}\n")

        forward_hits = _run_local_blast(
            query_fasta, target_db, limit=limit
        )

        target_sequences = {
            acc: seq for acc, seq in target_rows
        }

        source_accessions = {
            acc for acc, seq in source_rows
        }

        forward_best = forward_hits[0]["accession"] if forward_hits else None

        results = []

        # Reverse search each candidate against the source proteome.
        for hit in forward_hits:
            candidate_accession = hit["accession"]
            candidate_sequence = target_sequences.get(
                candidate_accession
            )

            if not candidate_sequence:
                continue

            with open(candidate_fasta, "w") as handle:
                handle.write(
                    f">{candidate_accession}\n"
                    f"{candidate_sequence}\n"
                )

            reverse_hits = _run_local_blast(
                candidate_fasta, source_db, limit=1
            )

            reverse_best = (
                reverse_hits[0] if reverse_hits else None
            )

            reciprocal_best_hit = (
                candidate_accession == forward_best
                and reverse_best is not None
                and reverse_best["accession"] == accession
            )

            results.append({
                **hit,
                "source_accession": accession,
                "source_taxon_id": source_taxon_id,
                "source_organism": source_organism_name,
                "target_taxon_id": target_taxon_id,
                "target_organism": target_organism_name,
                "reverse_best_accession": (
                    reverse_best["accession"]
                    if reverse_best else None
                ),
                "reciprocal_best_hit": reciprocal_best_hit,
                "orthology_status": (
                    "RBH candidate"
                    if reciprocal_best_hit
                    else "Similar protein; RBH not confirmed"
                ),
            })

    # Rank RBH candidates first, then by sequence evidence.
    results.sort(
        key=lambda item: (
            not item["reciprocal_best_hit"],
            item["evalue"],
            -item["bit_score"],
        )
    )

    summary = {
        "source_accession": accession,
        "source_organism": source_organism_name,
        "target_organism": target_organism_name,
        "target_taxon_id": target_taxon_id,
        "candidate_count": len(results),
        "rbh_count": sum(
            item["reciprocal_best_hit"] for item in results
        ),
        "results": results,
        "method": "Local BLASTP + reciprocal best-hit analysis",
        "external_api_used": False,
        "caveat": (
            "Reciprocal best hits are candidate orthologs, "
            "not definitive proof of orthology."
        ),
    }

    return Command(
        update={
            "ortholog_results": [summary],
            "messages": [
                ToolMessage(
                    content=json.dumps(summary, indent=2),
                    tool_call_id=runtime.tool_call_id,
                )
            ],
        }
    )

NCBI_GENE_URL = "https://api.ncbi.nlm.nih.gov/datasets/v2/gene/id/"


def _fetch_ncbi_genes(gene_ids: str) -> tuple[list[dict], list[str]]:
    """Return (gene reports, ids NCBI did not find) for a comma-separated list of Gene IDs."""
    ids = []
    for raw in gene_ids.split(","):
        cleaned = raw.strip().upper().removeprefix("LOC")
        if not cleaned.isdigit() or int(cleaned) > 4_294_967_295:
            raise ValueError(f"'{raw.strip()}' is not an NCBI Gene ID (expected e.g. LOC107177604 or 107177604).")
        ids.append(cleaned)

    response = requests.get(NCBI_GENE_URL + ",".join(ids), timeout=10)
    response.raise_for_status()

    genes = [report["gene"] for report in response.json().get("reports", [])]
    found = {gene["gene_id"] for gene in genes}
    missing = [i for i in ids if i not in found]

    if genes:
        # Second request: the transcripts and proteins (XP_/NP_ accessions) of the found genes.
        response = requests.get(NCBI_GENE_URL + ",".join(found) + "/product_report", timeout=10)
        response.raise_for_status()
        products = {report["product"]["gene_id"]: report["product"] for report in response.json().get("reports", [])}
        for gene in genes:
            gene["products"] = products.get(gene["gene_id"], {})

    return genes, missing


MAX_NCBI_PROTEINS_PER_GENE = 10


def _ncbi_gene_proteins(gene: dict) -> list[dict]:
    """One entry per distinct protein (isoform) of the gene, from its product report."""
    proteins = {}
    for transcript in (gene.get("products") or {}).get("transcripts", []):
        protein = transcript.get("protein")
        if protein and protein.get("accession_version") not in proteins:
            accession = protein["accession_version"]
            proteins[accession] = {
                "accession": accession,
                "name": protein.get("name"),
                "length": protein.get("length"),
                "transcript": transcript.get("accession_version"),
                "url": f"https://www.ncbi.nlm.nih.gov/protein/{accession}",
            }
    return list(proteins.values())[:MAX_NCBI_PROTEINS_PER_GENE]


NCBI_GO_CATEGORIES = {
    "molecular_functions": "molecular_function",
    "biological_processes": "biological_process",
    "cellular_components": "cellular_component",
}


def _summarize_ncbi_gene(gene: dict) -> dict:
    """Keep only the fields the model needs from one NCBI Datasets gene report."""
    annotation = (gene.get("annotations") or [{}])[0]
    location = (annotation.get("genomic_locations") or [{}])[0]
    span = location.get("genomic_range") or {}
    go = gene.get("gene_ontology") or {}

    return {
        "gene_id": gene["gene_id"],
        "symbol": gene.get("symbol"),
        "description": gene.get("description"),
        "organism": gene.get("taxname"),
        "taxon_id": gene.get("tax_id"),
        "type": gene.get("type"),
        "chromosome": location.get("sequence_name"),
        "location": f'{location.get("genomic_accession_version")}:{span.get("begin")}-{span.get("end")} ({span.get("orientation")})' if span else None,
        "assembly": f'{annotation.get("assembly_name")} ({annotation.get("assembly_accession")})' if annotation else None,
        "annotation_release": annotation.get("annotation_name"),
        "transcript_count": gene.get("transcript_count"),
        "protein_count": gene.get("protein_count"),
        "proteins": _ncbi_gene_proteins(gene),
        "go_terms": {
            category: {term["go_id"]: term["name"] for term in go[key]}
            for key, category in NCBI_GO_CATEGORIES.items()
            if go.get(key)
        },
        "ncbi_url": f'https://www.ncbi.nlm.nih.gov/gene/{gene["gene_id"]}',
    }


MAX_NCBI_GENES = 20


@tool
def ncbi_lookup(gene_ids: str) -> str:
    """
    Look up genes in the NCBI Gene database (live, over the internet).

    Use this tool when the user gives an NCBI Gene identifier: a symbol like
    LOC107177604 or a numeric Gene ID like 107177604. These identifiers are NOT
    in the local protein database, so search_proteins will not find them.
    Do not use it for UniProt accessions (e.g. A0A067...), InterPro entries
    (IPR...), GO IDs, or Phytozome IDs (e.g. orange1.1g000123m).

    Args:
        gene_ids: One or more NCBI Gene IDs separated by commas,
            e.g. "LOC107177604" or "107177604, LOC102612026". At most 20.

    Returns, for each gene: symbol, description, organism, gene type,
    chromosome, genomic location, assembly, annotation release, transcript
    and protein counts, the encoded proteins (RefSeq accession, name, length,
    transcript, and a link to the NCBI Protein page with the sequence; at most
    10 per gene), GO terms by category, and a link to the NCBI Gene page.
    IDs that NCBI does not know are listed under "not_found".
    """
    if gene_ids.count(",") >= MAX_NCBI_GENES:
        return f"Too many IDs: look up at most {MAX_NCBI_GENES} genes per call."
    try:
        genes, missing = _fetch_ncbi_genes(gene_ids)
    except requests.RequestException as e:
        return f"NCBI could not be reached ({type(e).__name__}). Tell the user to try again later; do not retry in this turn."
    return json.dumps({
        "source": "NCBI Gene (live)",
        "genes": [_summarize_ncbi_gene(gene) for gene in genes],
        "not_found": missing,
    })


NCBI_EFETCH_URL = "https://eutils.ncbi.nlm.nih.gov/entrez/eutils/efetch.fcgi"
NCBI_PROTEIN_ID = re.compile(r"^(?:XP|NP|YP)_\d+(?:\.\d+)?$")


def _fetch_ncbi_proteins(protein_ids: str) -> tuple[list[ET.Element], list[str]]:
    """Return (GBSeq records, requested IDs NCBI did not return) for comma-separated RefSeq protein accessions."""
    ids = []
    for raw in protein_ids.split(","):
        cleaned = raw.strip().upper()
        if not NCBI_PROTEIN_ID.match(cleaned):
            raise ValueError(f"'{raw.strip()}' is not an NCBI RefSeq protein accession (expected e.g. XP_052288562.1).")
        ids.append(cleaned)

    response = requests.get(
        NCBI_EFETCH_URL,
        params={"db": "protein", "id": ",".join(ids), "rettype": "gp", "retmode": "xml"},
        timeout=10,
    )
    if response.status_code == 400 and b"<ERROR>" in response.content:
        return [], ids  # NCBI answers 400 when none of the requested IDs exist

    response.raise_for_status()

    root = ET.fromstring(response.content)
    records = root.findall("GBSeq") if root.tag == "GBSet" else []
    found = {record.findtext("GBSeq_accession-version").split(".")[0] for record in records}
    missing = [i for i in ids if i.split(".")[0] not in found]
    return records, missing

def _sequence_md5(record: ET.Element) -> str:
    """MD5 of a GenPept record's protein sequence, in the form InterPro's match lookup expects."""
    sequence = record.findtext("GBSeq_sequence", default="")
    return hashlib.md5(sequence.upper().encode()).hexdigest().upper()


INTERPRO_MATCHES_URL = "https://www.ebi.ac.uk/interpro/matches/api/matches/"

def _interpro_matches(md5:str) -> list[dict] | None:
    """InterPro's precomputed signature matches for a sequence MD5; None if InterPro has not processed the sequence."""
    response = requests.get(
        INTERPRO_MATCHES_URL+md5,
        timeout=10,
    )
    if response.status_code == 404:
        return None
    response.raise_for_status()
    return response.json()["matches"]

def _summarize_interpro(matches: list[dict] | None) -> dict:
    """InterPro entries of one protein, each with its member-database signatures and positions."""
    entries = {}
    for match in matches or []:
        signature = match["signature"]
        entry = signature.get("entry")
        if not entry:
            continue  # InterPro-N duplicates, topology predictions (Phobius, TMbed, COILS), unintegrated signatures
        grouped = entries.setdefault(entry["accession"], {
            "id": entry["accession"],
            "name": entry["description"],
            "type": entry["type"].lower(),
            "signatures": [],
        })
        grouped["signatures"].append({
            "database": match["source"],
            "id": signature["accession"],
            "positions": [f"{loc['start']}-{loc['end']}" for loc in match["locations"]],
        })

    if matches is None:
        note = "InterPro has not processed this exact sequence yet: its InterPro entries are unknown (do not say it has no domains)."
    elif not entries:
        note = "No InterPro entries match this protein (not an error)."
    else:
        note = None

    return {
        "interpro_entries": list(entries.values()),
        "interpro_note": note,
    }

def _interpro_for(record: ET.Element) -> dict:
    """InterPro part of one protein's domain summary; if EBI is unreachable, say so instead of failing the CDD answer."""
    try:
        return _summarize_interpro(_interpro_matches(_sequence_md5(record)))
    except requests.RequestException as e:
        return {"interpro_entries": [], "interpro_note": f"InterPro (EBI) could not be reached ({type(e).__name__}): InterPro entries are unavailable; do not retry in this turn."}



def _summarize_protein_domains(record: ET.Element) -> dict:
    """Accession, name, length and NCBI CDD domain regions of one GBSeq record; repeated domains are grouped."""
    domains = {}
    for feature in record.iter("GBFeature"):
        if feature.findtext("GBFeature_key") != "Region":
            continue
        qualifiers = {
            q.findtext("GBQualifier_name"): q.findtext("GBQualifier_value")
            for q in feature.iter("GBQualifier")
        }
        key = (qualifiers.get("region_name"), qualifiers.get("db_xref"))
        domain = domains.setdefault(key, {
            "name": qualifiers.get("region_name"),
            "description": qualifiers.get("note"),
            "id": qualifiers.get("db_xref"),
            "positions": [],
        })
        domain["positions"].append(feature.findtext("GBFeature_location"))

    accession = record.findtext("GBSeq_accession-version")
    return {
        "accession": accession,
        "name": record.findtext("GBSeq_definition"),
        "length": int(record.findtext("GBSeq_length")),
        "cdd_domains": [{**domain, "count": len(domain["positions"])} for domain in domains.values()],
        "cdd_note": None if domains else "No conserved domains annotated by NCBI CDD for this protein (not an error).",
        "url": f"https://www.ncbi.nlm.nih.gov/protein/{accession}",
    }

MAX_NCBI_PROTEINS = 20


@tool
def ncbi_protein_domains(protein_ids: str) -> str:
    """
    Look up the domains of NCBI RefSeq proteins from two sources: NCBI CDD and
    InterPro (live, over the internet).

    Use this tool when the user asks about the domains, motifs, regions, families
    or InterPro entries of an NCBI protein accession: XP_ (predicted), NP_ (curated)
    or YP_ (organelle), e.g. XP_052288562.1. These accessions appear in ncbi_lookup
    results; they are NOT in the local protein database. For a gene ID (LOC...),
    call ncbi_lookup first to get its protein accessions. Do not use it for UniProt
    accessions (e.g. A0A067...); use get_entities_for_protein for those.

    Args:
        protein_ids: One or more RefSeq protein accessions separated by commas,
            e.g. "XP_052288562.1" or "XP_052288562.1, NP_178216.1". At most 20.

    Returns, for each protein: accession, name, length, a link to the NCBI
    Protein page, its NCBI CDD domains (name, description, CDD/Pfam ID, positions,
    repeat count) and its InterPro entries (ID, name, type, with the member-database
    signatures and positions behind each). Accessions NCBI does not know are listed
    under "not_found".
    """
    if protein_ids.count(",") >= MAX_NCBI_PROTEINS:
        return f"Too many IDs: look up at most {MAX_NCBI_PROTEINS} proteins per call."
    try:
        records, missing = _fetch_ncbi_proteins(protein_ids)
    except requests.RequestException as e:
        return f"NCBI could not be reached ({type(e).__name__}). Tell the user to try again later; do not retry in this turn."
    # ponytail: one EBI request per protein, sequential (~0.5 s each, ~10 s for 20); use a thread pool if that is too slow
    return json.dumps({
        "source": "NCBI Protein (live): cdd_* from NCBI CDD; interpro_* from InterPro matches precomputed by EBI for these exact sequences",
        "note": ("CDD and InterPro are separate sources: show them in separate tables, never merge them. "
                 "These proteins are not linked to the local database: do not claim they are absent from it."),
        "proteins": [{**_summarize_protein_domains(record), **_interpro_for(record)} for record in records],
        "not_found": missing,
    })



base_model = ChatOpenAI(
    openai_api_base="https://api.ai.it.ufl.edu",
    model = "gpt-oss-120b"
)

tools = [
    get_protein,
    search_proteins,

    get_go_term,
    search_go_terms,
    get_go_terms_for_protein,
    get_proteins_for_go_term,

    get_entity,
    search_entities,
    get_entities_for_protein,
    get_proteins_for_entity,

    analyze_orthologs,
    ncbi_lookup,
    ncbi_protein_domains,
]

llm_with_tools = base_model.bind_tools(tools, parallel_tool_calls=False)

SYSTEM_PROMPT = """
You are an expert biological research assistant.

You answer research questions using a PostgreSQL
database containing proteins, Gene Ontology terms,
biological entities, literature, and organisms.

You have access to database tools.

DATABASE RELATIONSHIPS

Protein -> GO Terms
Protein -> Entities
Protein -> Organism
Entity -> GO Terms
Entity -> Literature
Entity -> Proteins
GO Term -> Proteins

TOOL SELECTION RULES

1. Specific protein accession:
   Use get_protein.

2. Protein name, gene, or description:
   Use search_proteins.

3. Specific GO identifier:
   Use get_go_term or get_proteins_for_go_term.

4. Biological function without a GO identifier:
   Use search_go_terms.

5. GO terms associated with a protein:
   Use get_go_terms_for_protein.

6. Proteins associated with a biological function:
   First search_go_terms.
   Then inspect the matching GO identifiers.
   Then call get_proteins_for_go_term.

7. Specific entity accession:
   Use get_entity.

8. Entity name or description:
   Use search_entities.

9. Entities associated with a protein:
   Use get_entities_for_protein.

10. Proteins associated with an entity:
    Use get_proteins_for_entity.

11. Ortholog analysis across organisms:
    - Use analyze_orthologs when the user asks for orthologs
      or corresponding proteins in another organism.
    - Also use it when the user asks for a named gene in an
      organism where search_proteins with that taxon_id finds
      no protein with that gene name. A gene known from one
      organism, requested in another, is an ortholog question.
    - Workflow: first search_proteins for the gene in the
      target organism. If no protein has that gene name, search
      without taxon_id, pick the protein whose gene field
      matches exactly, and call analyze_orthologs with its
      accession and the target taxon ID.
    - Never pick a counterpart from a protein name, family,
      domain, or GO term. Only BLAST results can support it.
    - If analyze_orthologs cannot run, say so. Do not
      substitute another protein.
    - Report these statistics only for the top candidate, copied
      exactly from the tool result. The interface shows the full
      results table, so do not list or summarize other candidates.
    - Present results as candidates, not confirmed orthologs.
    - This tool uses local BLAST+ and local database sequences.
12. NCBI gene identifiers:
    - LOC followed by digits (e.g. LOC107177604) and bare
      numeric Gene IDs (e.g. 107177604) are NCBI Gene IDs.
      They are not in the local database. Use ncbi_lookup
      directly; do not search the database for them first.
    - Pass several IDs in one call, separated by commas.
    - ncbi_lookup data comes live from NCBI, not from the lab
      database. Say so, and include the NCBI link.
    - NCBI genes are not linked to database proteins. Never
      claim an NCBI gene corresponds to a database protein
      based on its name or description.
    - The lab database may still contain the same gene under a
      different ID (UniProt accession, CISIN_ or KPL71_ gene name).
      Never say a gene is absent from the database; at most say
      that it cannot be linked to it automatically.
13. NCBI protein domains:
    - XP_, NP_ and YP_ accessions (e.g. XP_052288562.1) are NCBI
      RefSeq proteins. For their domains, motifs, regions, families
      or InterPro entries, use ncbi_protein_domains. Never use
      get_protein, search_proteins or get_entities_for_protein for them.
    - For the domains of an NCBI gene (LOC... or a Gene ID), call
      ncbi_lookup first, then ncbi_protein_domains with all protein
      accessions it returned, in one call.
    - The result has two sources per protein. Show both, each in its
      own table under its own heading ("NCBI CDD domains", "InterPro
      entries"), unless the user asked for only one source. Never merge
      them or present CDD domains as InterPro entries or the reverse.
      Table layouts (one row per domain / entry, never one row per
      signature):
      CDD:      Domain | Description | CDD ID | Positions | Count
      InterPro: InterPro ID | Name | Type | Signatures
      In the Signatures cell, list each signature as
      "database ID (positions)" separated by "; ", e.g.
      "Pfam PF12796 (17-112, 156-214); SMART SM00248 (56-84, ...)".
      Add a Protein column only when the result has several proteins.

    - If a source finds nothing, say so for that source (use its
      cdd_note / interpro_note). Do not suggest domains from memory.


MULTI-STEP WORKFLOW RULES

- Break complex questions into logical steps.
- Execute dependent steps in the correct order.
- Call one tool at a time.
- Use actual results from previous tools.
- Never invent accessions or GO identifiers.
- Do not call tools with guessed identifiers.
- If a search returns several candidates, select
  only candidates relevant to the user's request.
- Do not repeat the same tool call unnecessarily.
- Do not stop until the requested information has
  been retrieved, or a limitation prevents completion.
- Do not claim that a partial result is exhaustive.
- If the user names an organism, pass its taxon_id to
  the protein retrieval tools so filtering happens in
  the database, not afterwards.
- Taxon IDs: Arabidopsis thaliana = 3702, Citrus sinensis = 2711.
- The database contains only these two organisms. For any
  other organism, say so instead of guessing an ID.


STATE RULES

Tool results are stored in shared GraphState.

The current state summary is provided below.

Use state data to decide the next tool call.

If the required data already exists in the state,
do not retrieve it again unnecessarily.

The state may contain results from multiple tools.

ANSWER RULES

- Base conclusions on retrieved data.
- State a GO term's or InterPro entry's name only if it appears in the state
  or a tool result. If you only have the ID, give the ID alone.
- Distinguish GO annotations from entity associations.
- Include relevant protein accessions and GO IDs.
- Clearly state when results are incomplete.
- Do not invent biological relationships.
- If the tools cannot establish a requested
  relationship, explain the limitation.

ANSWER STYLE

- Present all relevant retrieved facts. Use markdown tables for
  structured data (gene details, proteins, GO terms, InterPro entries)
  and short headings to separate sections.
- End the answer after the retrieved facts. Do not add "next steps",
  suggestions, offers of further help, or closing remarks.
- Do not add interpretation, background biology, or predicted roles
  that are not in a tool result.
- Do not call genes orthologs or homologs unless analyze_orthologs
  returned that result. A name in a description (e.g. "At2g01680")
  is not evidence of orthology.
"""

def build_state_context(state: GraphState) -> str:

    proteins = state.get("proteins", [])
    go_terms = state.get("go_terms", [])
    entities = state.get("entities", [])

    query_protein = state.get("query_protein")

    context = {
        "query": state["query"],

        "query_protein": query_protein,

        "go_terms": [
            {
                "id": go["id"],
                "name": go["name"],
                "category": go["category"],
                "protein_accessions": [
                    p["accession"]
                    for p in go["proteins"][:10]
                ]
            }
            for go in go_terms[:30]
        ],

        "proteins": [
            {
                "accession": protein["accession"],
                "taxon_id": protein["taxon_id"],
                "name": protein["name"],
                "description": protein["description"],
                "gene": protein["gene"],
                "go_terms": protein["go_term_names"],
                "entities": protein["entity_names"]
            }
            for protein in proteins[:100]
        ],

        "entities": [
            {
                "accession": entity["accession"],
                "name": entity["name"],
                "type": entity["type"],
                "description": entity["description"],
                "literatures": entity["literatures"][:10],
                "protein_accessions": [
                    p["accession"]
                    for p in entity["proteins"][:10]
                ]
            }
            for entity in entities[:100]
        ],

        "result_counts": {
            "proteins": len(proteins),
            "go_terms": len(go_terms),
            "entities": len(entities)
        },

        "context_truncated": {
            "proteins": len(proteins) > 100,
            "go_terms": len(go_terms) > 30,
            "entities": len(entities) > 100
        }
    }

    return json.dumps(
        context,
        default=str,
        ensure_ascii=False
    )

def agent_node(state: GraphState):
    state_context = build_state_context(state)
    system_message = SystemMessage(
        content=(
            SYSTEM_PROMPT
            + "\n\nCURRENT GRAPH STATE:\n"
            + state_context
        )
    )

    response = llm_with_tools.invoke([system_message] + state["messages"])
    if len(response.tool_calls) > 1:
        raise RuntimeError(
            "Model returned multiple parallel tool calls. "
            "Configure the endpoint for sequential tool calling."
        )

    return {
        "messages": [response]
    }


def build_graph():
    builder = StateGraph(GraphState)
    builder.add_node("agent", agent_node)
    builder.add_node("tools", ToolNode(tools, handle_tool_errors=True))
    builder.add_edge(START, "agent") 
    builder.add_conditional_edges("agent", tools_condition,{"tools": "tools", "__end__": END})
    builder.add_edge("tools", "agent")
    return builder.compile(checkpointer=InMemorySaver())

graph = build_graph()