import os
from qdrant_client import QdrantClient
from qdrant_client.models import Filter, FieldCondition, MatchValue
import openai
import logging
from dotenv import load_dotenv
load_dotenv()

logger = logging.getLogger("api")

class RAGService:
    def __init__(self):
        import time
        self.model_name = os.getenv('EMBEDDING_MODEL', 'all-MiniLM-L6-v2')
        self.qdrant_url = os.getenv('QDRANT_URL')
        self.qdrant_key = os.getenv('QDRANT_API_KEY')
        self.qdrant_collection = os.getenv('QDRANT_COLLECTION', 'mrdu_knowledge_base_v3')
        self.openrouter_key = os.getenv('OPENROUTER_API_KEY')
        self.openrouter_model = os.getenv('OPENROUTER_MODEL', 'google/gemma-4-31b-it')
        
        # Configurable timeouts
        self.openrouter_connect_timeout = float(os.getenv('OPENROUTER_CONNECT_TIMEOUT', '10.0'))
        self.openrouter_read_timeout = float(os.getenv('OPENROUTER_READ_TIMEOUT', '45.0'))

        # 1. Qdrant connection and collection validation
        self.qdrant_client = None
        self._connect_qdrant()

        # 2. Embedding Model initialization (FastEmbed ONNX)
        from fastembed import TextEmbedding
        fastembed_model = self.model_name if "/" in self.model_name else f"sentence-transformers/{self.model_name}"
        logger.info(f"[RAG_INIT] Loading FastEmbed ONNX model: {fastembed_model}")
        t_emb = time.time()
        self.model = TextEmbedding(model_name=fastembed_model)
        logger.info(f"[RAG_INIT] Embedding model loaded in {time.time()-t_emb:.2f}s")

        # 3. Reranker initialization (configurable via ENABLE_RERANKER)
        enable_reranker = os.getenv('ENABLE_RERANKER', 'true').strip().lower() in ('true', '1', 'yes')
        self.reranker_model_name = os.getenv('RERANKER_MODEL', 'cross-encoder/ms-marco-MiniLM-L-6-v2')
        self.reranker = None
        if enable_reranker:
            try:
                from sentence_transformers import CrossEncoder
                logger.info(f"[RAG_INIT] Loading reranker model: {self.reranker_model_name}")
                t_re = time.time()
                self.reranker = CrossEncoder(self.reranker_model_name)
                logger.info(f"[RAG_INIT] Reranker model loaded in {time.time()-t_re:.2f}s")
            except Exception as e:
                logger.warning(f"[RAG_INIT] Could not load reranker ({e}). Gracefully falling back to default vector retrieval.")
                self.reranker = None
        else:
            logger.info("[RAG_INIT] Reranker disabled via ENABLE_RERANKER=false.")

        # 4. OpenRouter / LLM Client initialization
        if not self.openrouter_key:
            logger.warning("[RAG_INIT] OpenRouter configuration is missing.")

        import httpx
        logger.info("[RAG_INIT] Initializing OpenAI client for OpenRouter...")
        self.llm_client = openai.OpenAI(
            base_url="https://openrouter.ai/api/v1",
            api_key=self.openrouter_key,
            timeout=httpx.Timeout(
                connect=self.openrouter_connect_timeout,
                read=self.openrouter_read_timeout,
                write=10.0,
                pool=10.0
            ),
            max_retries=1
        ) if self.openrouter_key else None

    def _connect_qdrant(self):
        """Initialize and validate the Qdrant client and configured collection."""
        import time

        qdrant_url = getattr(self, 'qdrant_url', None)
        qdrant_key = getattr(self, 'qdrant_key', None)
        qdrant_collection = getattr(self, 'qdrant_collection', 'mrdu_knowledge_base_v3')

        if not qdrant_url or not qdrant_key:
            logger.warning("[RAG_INIT] Qdrant configuration is missing.")
            self.qdrant_client = None
            return

        logger.info(f"[RAG_INIT] Connecting to Qdrant at {qdrant_url[:35]}...")
        t_qd = time.time()
        try:
            client = QdrantClient(url=qdrant_url, api_key=qdrant_key, timeout=30.0)
            collections = [c.name for c in client.get_collections().collections]
            if qdrant_collection in collections:
                info = client.get_collection(qdrant_collection)
                logger.info(
                    f"[RAG_INIT] Qdrant connected in {time.time()-t_qd:.2f}s! "
                    f"Collection '{qdrant_collection}' active with {info.points_count} vectors."
                )
            else:
                logger.error(
                    f"[RAG_INIT] Configured collection '{qdrant_collection}' not found in Qdrant. "
                    f"Available collections: {collections}"
                )
            self.qdrant_client = client
        except Exception as e:
            logger.error(f"[RAG_INIT] Failed to connect/validate Qdrant collection in {time.time()-t_qd:.2f}s: {e}")
            self.qdrant_client = None

    def rewrite_query(self, query: str, history: list) -> str:
        if not history or not self.llm_client:
            return query
            
        if len(history) < 2:
            return query
            
        sys_prompt = """You rewrite university-chatbot queries into standalone retrieval questions.

    Decide whether the CURRENT QUERY expresses an intent or is a follow-up fragment:
    - A complete question or topic phrase that names an information need expresses its own intent (for example, "How many seats are there in B.Tech EEE?", "fees for EEE", "eligibility for EEE", or "documents required"). Keep that intent, even if it differs from history.
    - A short entity/noun-phrase fragment without a requested information type (for example, "btech eee", "cse", "mtech", or "hostel") is a follow-up. Inherit the intent from the MOST RECENT preceding user question that clearly expressed one.

    For follow-ups and partial questions:
    - The latest clear user intent takes precedence over every older topic.
    - If the current query specifies a specialization (like "EEE") but omits the degree program (like "B.Tech"), INHERIT the degree program from the recent context unless the new query explicitly overrides it (e.g., "fee for MBA" overrides B.Tech).
    - Replace the prior entity with the entity in the current query while keeping the inherited degree context where appropriate.
    - Never turn an entity fragment into a generic request to describe the program. For example, after "fee structure", "btech eee" means "What is the fee structure for B.Tech EEE at MRDU?", not "Tell me about B.Tech EEE."

    If there is no prior intent, make a reasonable standalone question without inventing a specific topic. Preserve a complete current question unchanged unless a small clarification is needed (like adding the university name or inherited degree). Do not answer; output only the rewritten question."""
        
        messages = [{"role": "system", "content": sys_prompt}]
        
        # Keep only recent turns; the system prompt gives the latest clear user intent priority.
        recent_history = history[-4:] if len(history) > 4 else history
        for msg in recent_history:
            # Need to handle dictionary vs object depending on how it's passed
            role = msg.role if hasattr(msg, 'role') else msg.get('role', 'user')
            content = msg.content if hasattr(msg, 'content') else msg.get('content', '')
            
            # Truncate long assistant answers so they don't dilute the query rewriter prompt
            if role == 'assistant' and len(content) > 150:
                content = content[:150] + "..."
                
            messages.append({"role": role, "content": content})
            
        messages.append({"role": "user", "content": f"New query: {query}"})
        
        try:
            resp = self.llm_client.chat.completions.create(
                model=self.openrouter_model,
                messages=messages,
                temperature=0.0,
                max_tokens=60
            )
            rewritten = resp.choices[0].message.content.strip(' "')
            if rewritten.lower().startswith("rewritten query:"):
                rewritten = rewritten.split(":", 1)[1].strip(' "')
            return rewritten if rewritten else query
        except Exception as e:
            logger.warning(f"Query rewriting failed: {e}")
            return query


    def retrieve(self, query: str, campus=None, category=None, program=None, regulation=None, limit=5):
        if getattr(self, 'qdrant_client', None) is None:
            if getattr(self, 'qdrant_url', None) and getattr(self, 'qdrant_key', None):
                logger.info("[RETRIEVE] Qdrant client was uninitialized; attempting reconnection...")
                self._connect_qdrant()
            if getattr(self, 'qdrant_client', None) is None:
                logger.error("[RETRIEVE] Qdrant client not initialized. Cannot retrieve context.")
                raise RuntimeError("Qdrant client is not initialized or unreachable.")

        import re
        import time
        t_start = time.time()
        # Basic Query Expansion
        expanded_query = query.lower()

        if any(w in expanded_query for w in ['programme', 'programmes', 'course', 'courses']):
            expanded_query += " programmes courses programme portfolio sanctioned intake undergraduate postgraduate"
        elif any(w in expanded_query for w in ['contact', 'email', 'phone', 'address']):
            expanded_query += " contact details phone email address admissions official"
            
        # Targeted Alias Expansion for MRDU terminology
        if re.search(r'\bmakeup exam(s)?\b', expanded_query):
            expanded_query += " supplementary examinations backlogs"
        if re.search(r'\bcgpa\b|\bgpa\b', expanded_query):
            expanded_query += " sgpa cgpa computation academic regulations grade points"

        t_emb_start = time.time()
        vec = next(self.model.embed([expanded_query])).tolist()
        t_emb = time.time() - t_emb_start

        must_conditions = []
        if campus: must_conditions.append(FieldCondition(key="campus", match=MatchValue(value=campus)))
        if category: must_conditions.append(FieldCondition(key="category", match=MatchValue(value=category)))
        if program: must_conditions.append(FieldCondition(key="program", match=MatchValue(value=program)))
        if regulation: must_conditions.append(FieldCondition(key="regulation", match=MatchValue(value=regulation)))

        query_filter = Filter(must=must_conditions) if must_conditions else None

        pre_rerank_limit = max(25, limit * 5)
        t_qd_start = time.time()
        hits = self.qdrant_client.query_points(
            collection_name=self.qdrant_collection,
            query=vec,
            query_filter=query_filter,
            limit=pre_rerank_limit
        ).points
        t_qd = time.time() - t_qd_start

        if not hits:
            logger.info(f"[RETRIEVE] Embedding: {t_emb:.3f}s | Qdrant: {t_qd:.3f}s | Retrieved 0 points.")
            return []

        if not self.reranker:
            logger.info(f"[RETRIEVE] Embedding: {t_emb:.3f}s | Qdrant: {t_qd:.3f}s | Retrieved {len(hits)} points (Reranker disabled). Total: {time.time()-t_start:.3f}s")
            return hits[:limit]

        # Rerank using the expanded query so aliases are evaluated correctly
        t_re_start = time.time()
        pairs = [[expanded_query, h.payload.get('content', '')] for h in hits]
        scores = self.reranker.predict(pairs)

        # Assign cross-encoder scores and sort
        for h, score in zip(hits, scores):
            h.score = float(score)

        hits.sort(key=lambda x: x.score, reverse=True)
        t_re = time.time() - t_re_start
        logger.info(f"[RETRIEVE] Embedding: {t_emb:.3f}s | Qdrant: {t_qd:.3f}s | Reranker: {t_re:.3f}s | Total: {time.time()-t_start:.3f}s (returning top {min(limit, len(hits))})")
        return hits[:limit]

    @staticmethod
    def _is_refusal_or_oos(text: str) -> bool:
        """Return True if the generated answer is a standard refusal or out-of-scope notice."""
        stripped = (text or "").strip()
        return (
            stripped.startswith("I couldn't find enough information in the MRDU knowledge base")
            or stripped.startswith("This topic is out of scope")
        )

    def _prepare_generation(self, query: str, hits, history=None):
        """Validate scope/score thresholds and build grounded sources and LLM messages."""
        if history is None:
            history = []

        # 1. Scope Guard (preserved)
        query_lower = query.lower()
        if any(kw in query_lower for kw in ['mba', 'bba', 'bca', 'mca', 'unrelated university']):
            return {
                "guard_response": "This topic is out of scope. I can only provide information about MRDU's B.Tech and M.Tech programs.",
                "out_of_scope": True,
                "sources": [],
                "messages": [],
            }

        # 2. Quality Threshold Guard
        if not hits or hits[0].score < -15.0:
            return {
                "guard_response": "I couldn't find enough information in the MRDU knowledge base to answer that accurately.",
                "out_of_scope": False,
                "sources": [],
                "messages": [],
            }

        # 3. Grounded Context
        context_parts = []
        sources = []
        for h in hits:
            content = h.payload.get('content', '')
            title = h.payload.get('title', 'Unknown Document')
            url = h.payload.get('source_url', 'Unknown URL')
            campus = h.payload.get('campus', 'main')
            context_parts.append(f"--- Document: {title} (Campus: {campus}) ---\n{content}")

            # Format source output
            sources.append({
                "title": f"MRDU {title}",
                "url": url,
                "chunk_id": h.payload.get('chunk_id', ''),
                "score": round(h.score, 4)
            })

        context = "\n\n".join(context_parts)

        system_prompt = f"""
You are an expert academic assistant for MRDU (Malla Reddy Deemed to be University).
Answer the user's specific question directly using ONLY the provided context.
You must use the provided context to answer the question, even if the context uses synonyms (e.g. "supplementary" for "makeup") or ambiguous wording (e.g. "as applicable").
If the provided context is completely irrelevant and does not contain the answer or a directly equivalent concept, explicitly state: "I couldn't find enough information in the MRDU knowledge base to answer that accurately."
Keep answers concise while retaining necessary qualifications. Focus exclusively on B.Tech and M.Tech programs.

CRITICAL INFERENCE RULES:
1. Do not add campus-specific claims unless the retrieved evidence supports them.
2. Do not introduce facts from conversational history that are absent from the retrieved context.
3. For conflicting intake figures such as 720 and 960, explain the discrepancy only when relevant and supported; do not arbitrarily choose a figure.
4. Never infer or explain discrepancies unless the provided knowledge-base context explicitly explains them.
5. Recognize standard academic synonyms (e.g., "makeup exams" are equivalent to "supplementary examinations").
6. If the context states a process is defined elsewhere (e.g., "defined in the academic regulations"), state exactly that instead of saying you couldn't find the information. Do not invent the exact formula if it's missing.
7. If the context uses ambiguous wording like "as applicable" (e.g., "GATE/merit as applicable"), explain exactly what the source says rather than claiming it as a universal requirement or refusing to answer.
8. If the user asks for information about a specific specialization (e.g., 'fee for B.Tech EEE') but the context only contains general information for the broader program (e.g., general 'B.Tech fee'), DO NOT say you cannot find the information. Instead, state the general program information (e.g., indicative B.Tech fee) and explicitly clarify that you could not find the specific specialization details.

FORMATTING RULES:
1. Use standard Markdown syntax (e.g., **text** for bold, - item for lists).
2. Never output literal backslashes before Markdown characters. Do not escape Markdown syntax.

Context:
{context}
"""

        messages = [{"role": "system", "content": system_prompt}]
        for msg in history:
            role = msg.role if hasattr(msg, 'role') else msg.get('role', 'user')
            content = msg.content if hasattr(msg, 'content') else msg.get('content', '')
            messages.append({"role": role, "content": content})
        messages.append({"role": "user", "content": query})

        return {
            "guard_response": None,
            "out_of_scope": False,
            "sources": sources,
            "messages": messages,
        }

    def generate_answer(self, query: str, hits, history=None):
        if history is None:
            history = []

        prepared = self._prepare_generation(query, hits, history)
        if prepared["guard_response"] is not None:
            return {
                "answer": prepared["guard_response"],
                "sources": []
            }

        sources = prepared["sources"]
        messages = prepared["messages"]

        if self.llm_client:
            logger.info(f"[LLM] Calling OpenRouter model '{self.openrouter_model}'...")
            import time
            t_llm_start = time.time()
            try:
                resp = self.llm_client.chat.completions.create(
                    model=self.openrouter_model,
                    messages=messages,
                    temperature=0.0,
                    max_tokens=1000
                )
                raw_content = resp.choices[0].message.content if resp.choices and resp.choices[0].message else None
                llm_answer = (raw_content or "").strip()
                if not llm_answer:
                    logger.warning("[LLM] OpenRouter returned an empty response.")
                    llm_answer = "The AI service returned an empty response. Please try again in a few moments."
                    sources = []
                logger.info(f"[LLM] OpenRouter response received in {time.time()-t_llm_start:.2f}s")
            except Exception as e:
                logger.error(f"[LLM] OpenRouter call failed after {time.time()-t_llm_start:.2f}s: {type(e).__name__}: {e}")
                llm_answer = "The AI service is currently unavailable. Please try again in a few moments."
                sources = []
        else:
            logger.warning("[LLM] OpenRouter client not configured (missing API key).")
            llm_answer = "API key missing. Unable to generate answer."
            sources = []

        if self._is_refusal_or_oos(llm_answer):
            sources = []

        return {
            "answer": llm_answer,
            "sources": sources
        }

    def generate_answer_stream(self, query: str, hits, history=None):
        import json
        if history is None:
            history = []

        prepared = self._prepare_generation(query, hits, history)
        if prepared["guard_response"] is not None:
            payload = {
                "clear_sources": True,
                "answer_chunk": prepared["guard_response"]
            }
            if prepared["out_of_scope"]:
                payload["out_of_scope"] = True
            yield json.dumps(payload) + "\n"
            return

        sources = prepared["sources"]
        messages = prepared["messages"]

        yield json.dumps({"sources": sources}) + "\n"

        if self.llm_client:
            logger.info(f"[LLM_STREAM] Calling OpenRouter model '{self.openrouter_model}' (stream=True)...")
            import time
            t_stream_start = time.time()
            try:
                resp = self.llm_client.chat.completions.create(
                    model=self.openrouter_model,
                    messages=messages,
                    temperature=0.0,
                    max_tokens=1000,
                    stream=True
                )
                full_answer = ""
                chunk_count = 0
                for chunk in resp:
                    if chunk.choices and chunk.choices[0].delta and chunk.choices[0].delta.content:
                        content_piece = chunk.choices[0].delta.content
                        full_answer += content_piece
                        chunk_count += 1
                        yield json.dumps({"answer_chunk": content_piece}) + "\n"

                logger.info(f"[LLM_STREAM] Stream completed in {time.time()-t_stream_start:.2f}s ({chunk_count} chunks, {len(full_answer)} chars).")

                if not full_answer.strip():
                    logger.warning("[LLM_STREAM] OpenRouter stream completed with empty content.")
                    yield json.dumps({"clear_sources": True, "error": "The AI service returned an empty response. Please try again in a few moments."}) + "\n"
                elif self._is_refusal_or_oos(full_answer):
                    yield json.dumps({"clear_sources": True}) + "\n"
                else:
                    followups = self.generate_followup_questions(query, full_answer, history)
                    if followups:
                        yield json.dumps({"type": "followup_questions", "questions": followups}) + "\n"
            except Exception as e:
                logger.error(f"[LLM_STREAM] OpenRouter streaming error after {time.time()-t_stream_start:.2f}s: {type(e).__name__}: {e}")
                yield json.dumps({"clear_sources": True, "error": "The AI service is currently unavailable. Please try again in a few moments."}) + "\n"
        else:
            logger.warning("[LLM_STREAM] OpenRouter client not configured (missing API key).")
            yield json.dumps({"clear_sources": True, "error": "API key missing. Unable to generate answer."}) + "\n"

    def generate_followup_questions(self, original_query: str, full_answer: str, history: list) -> list[str]:
        if not self.llm_client:
            return []
        
        system_prompt = """
You are an expert academic assistant for MRDU. Based on the user's last question and your answer, generate exactly 1-2 concise, context-aware follow-up questions that the user might want to ask next.
RULES:
1. Generate 1-2 short questions maximum.
2. Questions must be directly related to the current answer and MRDU's B.Tech/M.Tech programs.
3. Do not generate generic questions like "Would you like to know more?" or "Can I help with anything else?".
4. Do not invent facts or suggest unsupported questions.
5. Return ONLY a JSON object in this format: {"followups": ["Question 1", "Question 2"]}
6. If there is no meaningful follow-up, return {"followups": []}
"""
        messages = [{"role": "system", "content": system_prompt.strip()}]
        
        for msg in history[-2:]:
            role = msg.role if hasattr(msg, 'role') else msg.get('role', 'user')
            content = msg.content if hasattr(msg, 'content') else msg.get('content', '')
            messages.append({"role": role, "content": content})
            
        messages.append({"role": "user", "content": original_query})
        messages.append({"role": "assistant", "content": full_answer})
        
        try:
            resp = self.llm_client.chat.completions.create(
                model=self.openrouter_model,
                messages=messages,
                temperature=0.3,
                max_tokens=150,
                response_format={"type": "json_object"}
            )
            content = resp.choices[0].message.content
            
            import re
            import json
            
            def normalize(s):
                if not s: return ""
                return re.sub(r'\s+', ' ', re.sub(r'[^\w\s]', '', s.lower())).strip()

            content = re.sub(r'```json\s*', '', content)
            content = re.sub(r'```', '', content)
            
            parsed = json.loads(content)
            followups = parsed.get("followups", [])
            if not isinstance(followups, list):
                logger.error(f"LLM returned non-list followups: {followups}")
                return []
            
            history_texts = set()
            for msg in history:
                role = msg.role if hasattr(msg, 'role') else msg.get('role', 'user')
                txt = msg.content if hasattr(msg, 'content') else msg.get('content', '')
                
                if role == 'user':
                    history_texts.add(normalize(txt))
                
                # Check for previous assistant followups
                fqs = msg.followUpQuestions if hasattr(msg, 'followUpQuestions') else msg.get('followUpQuestions')
                if fqs:
                    for fq in fqs:
                        history_texts.add(normalize(fq))

            history_texts.add(normalize(original_query))
            
            filtered = []
            seen = set()
            for q in followups:
                q_clean = q.strip()
                if not q_clean:
                    continue
                q_norm = normalize(q_clean)
                if q_norm not in history_texts and q_norm not in seen:
                    filtered.append(q_clean)
                    seen.add(q_norm)
            
            logger.info(f"Generated followups: {filtered[:2]}")        
            return filtered[:2]
        except Exception as e:
            logger.error(f"Error generating follow-ups: {e}")
            return []

# Global singleton
rag_service = None

def get_rag_service():
    global rag_service
    if rag_service is None:
        rag_service = RAGService()
    return rag_service
