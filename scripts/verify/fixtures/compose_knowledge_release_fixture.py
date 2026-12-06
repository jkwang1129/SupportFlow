"""Verify knowledge upload, retrieval, embedding changes, and rollback through production ingress."""

import psycopg


def verify_knowledge_release(docker, environment, client, dsn, tenant, foreign, tenant_code, models):
    document_root = '/customer/kb/documents'
    keyword = 'refundvaultanchor'
    semantic = 'vaultsemanticprobe'
    old_marker = 'RELEASE_FACT_INITIAL'
    new_marker = 'RELEASE_FACT_REPLACED'
    foreign_marker = 'RELEASE_FACT_FOREIGN'
    old_model, new_model = (f'qwen:{model}' for model in models)

    def upload(token, title, content):
        return client.api('POST', document_root + '/upload', token, data={'title': title},
                          files={'file': ('refund-release.md', content.encode(), 'text/markdown')})

    def chunks(path, token, expected_model):
        records = client.api('GET', path + '/chunks', token)
        assert records and {record['vectorModel'] for record in records} == {expected_model}
        return records

    def search(token, query):
        return client.api('POST', '/customer/kb/search', token, data={'query': query, 'topK': 5})['results']

    def ask(token, question):
        return client.api('POST', '/customer/kb/ask', token, data={'question': question, 'topK': 5})

    def verify_hits(hits, doc_id, known_chunks, marker, model):
        assert hits and {hit['docId'] for hit in hits} == {doc_id}
        assert {hit['vectorModel'] for hit in hits} == {model}
        assert {hit['chunkId'] for hit in hits} <= {record['id'] for record in known_chunks}
        assert any(marker in hit['content'] for hit in hits)

    def verify_answer(result, doc_id, known_chunks):
        assert result['enough'] and result['citations']
        assert {citation['docId'] for citation in result['citations']} == {doc_id}
        assert {citation['chunkId'] for citation in result['citations']} <= {record['id'] for record in known_chunks}

    def change_query_model(model):
        environment['SUPPORTFLOW_AI_EMBEDDING_MODEL'] = model
        docker('up', '-d', '--no-deps', '--wait', '--wait-timeout', '120', '--no-build', 'ai-service')

    old_text = '\n\n'.join(
        f'# {section}\n{keyword} {old_marker}\n' + ' '.join([sentence] * 6)
        for section, sentence in (
            ('Refund delivery', 'The refund receipt is sent through the route listed when the order was first created.'),
            ('Ledger evidence', 'The bank acknowledgment is kept with the receipt until the settlement has been checked.'),
            ('Support follow-up', 'Contact the service team when the receipt and order reference show different destinations.'),
        )
    )
    own_doc = upload(tenant, 'Original refund reference', old_text)
    own_id = str(own_doc['id'])
    path = f'{document_root}/{own_id}'
    assert own_doc['indexStatus'] == 3 and own_doc['status'] == 1 and own_doc['chunkCount'] > 1
    with psycopg.connect(dbname='customer_db', **dsn) as db:
        assert db.execute("""
            SELECT file.file_name, file.file_size, file.biz_type
              FROM public.kb_document doc JOIN public.file_meta file
                   ON file.id=doc.file_id AND file.tenant_code=doc.tenant_code
             WHERE doc.tenant_code=%s AND doc.id=%s
            """, (tenant_code, int(own_id))).fetchone() == ('refund-release.md', len(old_text.encode()), 3)
    # File reindex reads the persisted RustFS object before staging the replacement index.
    reindexed = client.api('POST', path + '/reindex', tenant)
    assert reindexed['indexStatus'] == 3 and reindexed['chunkCount'] == own_doc['chunkCount']
    original_chunks = chunks(path, tenant, old_model)

    foreign_doc = upload(foreign, 'Other tenant refund reference', f'{keyword} {foreign_marker}')
    foreign_id = str(foreign_doc['id'])
    foreign_path = f'{document_root}/{foreign_id}'
    assert client.api('POST', foreign_path + '/status', foreign, data={'status': 3})['status'] == 3
    verify_hits(search(foreign, semantic), foreign_id, chunks(foreign_path, foreign, old_model),
                foreign_marker, old_model)
    assert client.api('GET', path, foreign, want_failure=True) == 40401

    draft_result = ask(tenant, semantic)
    assert not draft_result['enough'] and not draft_result['citations']
    assert client.api('POST', path + '/status', tenant, data={'status': 3})['status'] == 3
    verify_hits(search(tenant, semantic), own_id, original_chunks, old_marker, old_model)
    verify_answer(ask(tenant, semantic), own_id, original_chunks)
    bad_citation = ask(tenant, 'vaultinvalidcitationprobe')
    assert not bad_citation['enough'] and not bad_citation['citations'] and '[99]' not in bad_citation['answer']
    assert any(step['node'] == 'verify' and '引用未通过校验' in step['detail'] for step in bad_citation['steps'])

    change_query_model(models[1])
    assert not search(tenant, semantic), 'The old index must be absent from the vector-only probe'
    verify_hits(search(tenant, keyword), own_id, original_chunks, old_marker, old_model)
    new_content = f'{keyword} {new_marker}. The updated receipt is stored with the revised order record.'
    updated = client.api('PUT', path, tenant, data={'content': new_content})
    assert updated['indexStatus'] == 3 and updated['status'] == 3
    new_chunks = chunks(path, tenant, new_model)
    assert {row['id'] for row in original_chunks}.isdisjoint(row['id'] for row in new_chunks)
    verify_hits(search(tenant, semantic), own_id, new_chunks, new_marker, new_model)
    verify_answer(ask(tenant, semantic), own_id, new_chunks)

    option = client.api('GET', path + '/index/previous', tenant)
    assert option['chunkCount'] == len(original_chunks)
    rollback = path + '/index/rollback'
    request = {'versionId': option['versionId']}
    assert client.api('POST', rollback, foreign, data=request, want_failure=True) == 40401
    restored = client.api('POST', rollback, tenant, data=request)
    assert restored['status'] == 3 and restored['chunkCount'] == len(original_chunks)
    assert chunks(path, tenant, old_model) == original_chunks
    assert client.api('POST', rollback, tenant, data=request, want_failure=True) == 40901
    assert not search(tenant, semantic)
    verify_hits(search(tenant, keyword), own_id, original_chunks, old_marker, old_model)

    change_query_model(models[0])
    verify_hits(search(tenant, semantic), own_id, original_chunks, old_marker, old_model)
    verify_answer(ask(tenant, semantic), own_id, original_chunks)
    assert client.api('POST', path + '/status', tenant, data={'status': 4})['status'] == 4
    withdrawn = ask(tenant, semantic)
    assert not withdrawn['enough'] and not withdrawn['citations']

    return {'source': 'disposable_production_compose', 'embedding_provider': 'local_openai_protocol_fixture',
            'embedding_models': [old_model, new_model], 'original_chunk_count': len(original_chunks),
            'replacement_chunk_count': len(new_chunks), 'file_reindex_from_rustfs': True, 'draft_withheld': True,
            'cross_version_vector_hits_excluded': True, 'keyword_fallback_retained': True,
            'released_citations_match_active_chunks': True, 'invalid_citation_refused': True,
            'exact_previous_chunks_restored': True, 'foreign_and_repeated_rollbacks_rejected': True,
            'foreign_index_scoped_to_its_tenant': True, 'withdrawn_version_withheld': True}
