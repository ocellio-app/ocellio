-- migrations/0003_embeddings_hnsw.sql
CREATE INDEX embeddings_vec_idx ON embeddings
  USING hnsw (vector vector_cosine_ops);
