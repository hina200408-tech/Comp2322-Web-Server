#!/usr/bin/env python3
# -*- coding: utf-8 -*-

import socket
import threading
import os
import time
from email.utils import formatdate, parsedate_to_datetime
from datetime import datetime
import logging

# ========== Server Configuration ==========
HOST = '127.0.0.1'          # Listening address
PORT = 8080                 # Listening port (avoid using 80)
DOCUMENT_ROOT = './www'     # Web document root
LOG_FILE = 'server.log'     # Log file path
BUFFER_SIZE = 8192          # Receive buffer size
KEEP_ALIVE_TIMEOUT = 5      # Timeout for waiting for the next request on persistent connection (seconds)

# Thread-safe log lock
log_lock = threading.Lock()

# File extension to Content-Type mapping
MIME_TYPES = {
    '.html': 'text/html',
    '.htm': 'text/html',
    '.txt': 'text/plain',
    '.css': 'text/css',
    '.js': 'application/javascript',
    '.jpg': 'image/jpeg',
    '.jpeg': 'image/jpeg',
    '.png': 'image/png',
    '.gif': 'image/gif',
    '.ico': 'image/x-icon',
}


# ========== Logging ==========
def log_request(client_ip, resource, status_code):
    """Log request to log file (thread-safe)"""
    timestamp = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
    log_line = f"{client_ip} [{timestamp}] \"{resource}\" {status_code}\n"
    with log_lock:
        with open(LOG_FILE, 'a', encoding='utf-8') as f:
            f.write(log_line)


# ========== Helper Functions ==========
def get_content_type(file_path):
    """Return Content-Type based on file extension"""
    ext = os.path.splitext(file_path)[1].lower()
    return MIME_TYPES.get(ext, 'application/octet-stream')


def get_file_last_modified(file_path):
    """Get file's last modification time (HTTP date format)"""
    if not os.path.exists(file_path):
        return None
    mtime = os.path.getmtime(file_path)
    return formatdate(mtime, usegmt=True)


def check_if_modified_since(file_path, if_modified_since_value):
    """
    Check whether the file has been modified after If-Modified-Since
    Returns True if not modified (should return 304), False if modified (should return 200)
    """
    if not if_modified_since_value or not os.path.exists(file_path):
        return False
    try:
        # Convert If-Modified-Since string to timestamp
        # Use email.utils.parsedate_to_datetime then convert to timestamp
        if_modified_dt = parsedate_to_datetime(if_modified_since_value)
        if_modified_ts = if_modified_dt.timestamp()
        # Get file modification timestamp, truncate to seconds
        file_ts = int(os.path.getmtime(file_path))  # Remove fractional seconds
        if file_ts <= if_modified_ts:
            return True
    except Exception:
        pass
    return False


def build_response_headers(status_code, content_type=None, content_length=None, last_modified=None, connection='close'):
    """
    Build response headers
    status_code: integer status code
    content_type, content_length: entity information
    last_modified: Last-Modified header value
    connection: 'keep-alive' or 'close'
    """
    status_text = {
        200: 'OK',
        304: 'Not Modified',
        400: 'Bad Request',
        403: 'Forbidden',
        404: 'Not Found',
    }.get(status_code, 'Internal Server Error')

    headers = [
        f"HTTP/1.1 {status_code} {status_text}",
        f"Date: {formatdate(time.time(), usegmt=True)}",
        f"Server: Comp2322MultiThreadServer/1.0",
        f"Connection: {connection}",
    ]

    if status_code == 200 or status_code == 304:
        if last_modified:
            headers.append(f"Last-Modified: {last_modified}")

    if status_code == 200:
        if content_type:
            headers.append(f"Content-Type: {content_type}")
        if content_length is not None:
            headers.append(f"Content-Length: {content_length}")

    # 304 response must not contain a message body, nor Content-Length/Type
    if status_code == 304:
        # Ensure no entity headers
        pass

    headers.append("\r\n")  # Trailing blank line
    return "\r\n".join(headers).encode('utf-8')


def send_error_response(conn, status_code, connection='close'):
    """Send error response (with simple HTML description)"""
    body = f"""
    <html>
    <head><title>{status_code} Error</title></head>
    <body>
    <h1>{status_code} {build_response_headers(status_code, connection=connection).split(b'\r\n')[0].decode().split(' ')[2]}</h1>
    <p>The server could not fulfill your request.</p>
    </body>
    </html>
    """.strip().encode('utf-8')
    content_type = 'text/html'
    content_length = len(body)

    response_headers = build_response_headers(
        status_code=status_code,
        content_type=content_type,
        content_length=content_length,
        connection=connection
    )
    conn.sendall(response_headers)
    if status_code != 304:   # 304 should not have a body
        conn.sendall(body)


def send_file_response(conn, file_path, method, connection, if_modified_since):
    """
    Handle file request (GET or HEAD), automatically detect 304
    """
    # Check if file exists and is a regular file
    if not os.path.exists(file_path):
        send_error_response(conn, 404, connection)
        return 404
    if not os.path.isfile(file_path):
        send_error_response(conn, 403, connection)   # Not a regular file (e.g., directory) -> forbidden
        return 403

    # Check read permission
    if not os.access(file_path, os.R_OK):
        send_error_response(conn, 403, connection)
        return 403

    # Get file metadata
    content_type = get_content_type(file_path)
    file_size = os.path.getsize(file_path)
    last_modified = get_file_last_modified(file_path)

    # Handle If-Modified-Since
    if check_if_modified_since(file_path, if_modified_since):
        # Return 304 Not Modified
        response_headers = build_response_headers(
            status_code=304,
            last_modified=last_modified,
            connection=connection
        )
        conn.sendall(response_headers)
        return 304

    # Normal 200 response
    response_headers = build_response_headers(
        status_code=200,
        content_type=content_type,
        content_length=file_size,
        last_modified=last_modified,
        connection=connection
    )
    conn.sendall(response_headers)

    if method == 'GET':
        # Send file content
        with open(file_path, 'rb') as f:
            remaining = file_size
            while remaining > 0:
                chunk = f.read(min(BUFFER_SIZE, remaining))
                if not chunk:
                    break
                conn.sendall(chunk)
                remaining -= len(chunk)
    # HEAD method sends no body

    return 200


def parse_http_request(data):
    """
    Parse HTTP request line and headers, return (method, path, headers, error_status)
    error_status is None if successful, otherwise the corresponding error code (400)
    """
    try:
        # Split request line and headers
        parts = data.split(b'\r\n\r\n', 1)
        if len(parts) < 2:
            return None, None, None, 400   # Incomplete request
        request_line_part = parts[0]
        # Request line + header lines
        lines = request_line_part.split(b'\r\n')
        if len(lines) < 1:
            return None, None, None, 400

        # Parse request line: METHOD SP PATH SP VERSION
        request_line = lines[0].decode('utf-8', errors='ignore')
        tokens = request_line.split()
        if len(tokens) != 3:
            return None, None, None, 400

        method = tokens[0].upper()
        path = tokens[1]
        # Protocol version ignored, but default HTTP/1.1 behavior is assumed

        # Only allow GET and HEAD
        if method not in ['GET', 'HEAD']:
            return method, path, None, 400

        # Parse headers (key: value)
        headers = {}
        for line in lines[1:]:
            line = line.decode('utf-8', errors='ignore')
            if ':' in line:
                key, value = line.split(':', 1)
                headers[key.strip().lower()] = value.strip()

        return method, path, headers, None

    except Exception:
        return None, None, None, 400


def resolve_file_path(request_path):
    """
    Convert request path to local file system path, with security check.
    Returns absolute path, or None if the path is illegal (e.g., contains '..').
    """
    # Remove query string (part after '?')
    if '?' in request_path:
        request_path = request_path.split('?', 1)[0]

    # Prevent directory traversal attack
    if '..' in request_path or request_path.startswith('/.'):
        return None

    # If path ends with '/', append index.html by default
    if request_path.endswith('/'):
        request_path += 'index.html'

    # Join with document root and normalize path
    base = os.path.abspath(DOCUMENT_ROOT)
    req_path = os.path.normpath(os.path.join(base, request_path.lstrip('/')))
    # Ensure final path is inside DOCUMENT_ROOT
    if not req_path.startswith(base):
        return None
    return req_path


# ========== Core: Handle a single client connection (supports persistent connections) ==========
def handle_client(conn, addr):
    """
    Handle a TCP connection (may contain multiple HTTP requests if Connection: keep-alive)
    """
    client_ip = addr[0]
    print(f"[+] New connection from {client_ip}:{addr[1]}")
    conn.settimeout(KEEP_ALIVE_TIMEOUT)   # Set timeout for persistent connection
    buffer = b''                           # Request data buffer
    keep_alive = False   # Default value to prevent undefined error

    while True:
        try:
            # Keep reading data until a complete HTTP request is parsed
            while b'\r\n\r\n' not in buffer:
                chunk = conn.recv(BUFFER_SIZE)
                if not chunk:
                    # Client closed connection
                    print(f"[-] Connection closed {client_ip}:{addr[1]}")
                    return
                buffer += chunk

            # Find the end of the request header (blank line)
            head_end = buffer.find(b'\r\n\r\n') + 4
            request_data = buffer[:head_end]
            # Keep remaining data (could be the start of the next request)
            buffer = buffer[head_end:]

            # Parse request
            method, path, headers, parse_err = parse_http_request(request_data)
            if parse_err:
                send_error_response(conn, parse_err, connection='close')
                log_request(client_ip, path if path else 'unknown', parse_err)
                # Parse error -> close connection immediately
                return

            # Get Connection header value
            conn_header = headers.get('connection', '').lower()
            # HTTP/1.1 defaults to keep-alive; if explicit 'close', close after response
            keep_alive = (conn_header != 'close')
            if not keep_alive:
                connection_mode = 'close'
            else:
                connection_mode = 'keep-alive'

            # Safely resolve file path
            file_path = resolve_file_path(path)
            if file_path is None:
                send_error_response(conn, 403, connection_mode)
                log_request(client_ip, path, 403)
                if not keep_alive:
                    return
                else:
                    # Continue to next request on the same connection
                    continue

            if path.endswith('/'):
                dir_path = os.path.join(DOCUMENT_ROOT, path.lstrip('/'))
                if os.path.isdir(dir_path):
                    # Directory exists but no default index file (because file_path is .../index.html and doesn't exist)
                    # Return 403 as required
                    send_error_response(conn, 403, connection_mode)
                    log_request(client_ip, path, 403)
                    if not keep_alive:
                        return
                    else:
                        continue

            # Get If-Modified-Since value (if present)
            if_modified_since = headers.get('if-modified-since', None)

            # Handle request (GET or HEAD)
            status = send_file_response(conn, file_path, method, connection_mode, if_modified_since)
            log_request(client_ip, path, status)

            # If not persistent connection, close connection
            if not keep_alive:
                print(f"[*] Closing connection (non-persistent) {client_ip}:{addr[1]}")
                return

            # Persistent connection: clear buffer and continue loop to wait for next request
            # Note: if buffer already contains partial next request, the loop will parse it directly
            continue

        except socket.timeout:
            # Persistent connection timeout waiting for next request, close connection
            print(f"[*] Connection timeout closing {client_ip}:{addr[1]}")
            return
        except Exception as e:
            print(f"[!] Error handling request {client_ip}:{addr[1]} - {e}")
            return
        finally:
            # Ensure connection is closed on unexpected errors
            if 'keep_alive' in locals() and not keep_alive:
                break


# ========== Main Server Class ==========
class MultiThreadWebServer:
    def __init__(self, host=HOST, port=PORT, root=DOCUMENT_ROOT):
        self.host = host
        self.port = port
        self.root = root
        self.server_socket = None

    def start(self):
        """Start server main loop"""
        # Check if document root exists; if not, create it
        if not os.path.exists(self.root):
            os.makedirs(self.root)
            # Create default test page
            with open(os.path.join(self.root, 'index.html'), 'w', encoding='utf-8') as f:
                f.write("<html><body><h1>It works!</h1><p>Multi-thread web server is running.</p></body></html>")
            with open(os.path.join(self.root, 'test.txt'), 'w', encoding='utf-8') as f:
                f.write("This is a plain text file for testing.")
            print(f"[*] Document root created: {self.root} with test files")

        # Create server socket
        self.server_socket = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.server_socket.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.server_socket.bind((self.host, self.port))
        self.server_socket.listen(5)
        print(f"[✓] Web server started on {self.host}:{self.port}")
        print(f"[✓] Document root: {os.path.abspath(self.root)}")
        print(f"[✓] Log file: {LOG_FILE}")
        print("[✓] Waiting for client connections... (Ctrl+C to stop)\n")

        try:
            while True:
                conn, addr = self.server_socket.accept()
                # Create a new thread for each client connection
                client_thread = threading.Thread(target=handle_client, args=(conn, addr), daemon=True)
                client_thread.start()
        except KeyboardInterrupt:
            print("\n[!] Server is shutting down...")
        finally:
            if self.server_socket:
                self.server_socket.close()


# ========== Program Entry ==========
if __name__ == '__main__':
    # Optional: allow changing port and document root via command line
    import sys
    port = PORT
    root = DOCUMENT_ROOT
    if len(sys.argv) > 1:
        try:
            port = int(sys.argv[1])
        except ValueError:
            pass
    if len(sys.argv) > 2:
        root = sys.argv[2]

    server = MultiThreadWebServer(port=port, root=root)
    server.start()