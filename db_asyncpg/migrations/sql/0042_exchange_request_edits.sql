CREATE TABLE exchange_request_edits (
    client_req_id TEXT NOT NULL REFERENCES exchange_request_links(client_req_id) ON DELETE CASCADE,
    operation_key TEXT NOT NULL,
    PRIMARY KEY (client_req_id, operation_key)
);
