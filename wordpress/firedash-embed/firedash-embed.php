<?php
/**
 * Plugin Name:       Fire Department Dashboard (firedash)
 * Description:       Shows a firedash dashboard that runs on your own server inside a password-protected page. Add the shortcode [firedash] to a page, then make the page password protected.
 * Version:           1.2.0
 * Requires at least: 6.0
 * Requires PHP:      7.4
 * License:           MIT
 * Text Domain:       firedash-embed
 *
 * How it works: visitors never reach your server. This site fetches the dashboard and its data from
 * firedash's HTTPS port, with the key from Settings → Fire dashboard, and only for visitors who have
 * entered the page's password. The connection is checked against your server's certificate pin, so
 * it can't be intercepted even though the certificate is self-signed.
 */

if ( ! defined( 'ABSPATH' ) ) {
	exit;
}

const FIREDASH_OPT = 'firedash_embed';

function firedash_opts() {
	return wp_parse_args(
		get_option( FIREDASH_OPT, array() ),
		array(
			'host'             => '',
			'port'             => 9481,
			'key'              => '',
			'pin'              => '',
			'require_password' => 1,
			'cache_minutes'    => 10,
			'start'            => '',
		)
	);
}

/* ------------------------------------------------------------------ talking to firedash */

/**
 * GET a path from firedash. Returns array(code, type, body) or WP_Error.
 */
function firedash_fetch( $path ) {
	$o = firedash_opts();
	if ( '' === $o['host'] || '' === $o['key'] || '' === $o['pin'] ) {
		return new WP_Error( 'firedash_setup', __( 'The fire dashboard plugin is not set up yet (Settings → Fire dashboard).', 'firedash-embed' ) );
	}
	if ( ! function_exists( 'curl_init' ) || ! defined( 'CURLOPT_PINNEDPUBLICKEY' ) ) {
		return new WP_Error( 'firedash_curl', __( 'This server\'s PHP has no curl with certificate pinning, so the connection can\'t be checked.', 'firedash-embed' ) );
	}
	$host = $o['host'];
	if ( false !== strpos( $host, ':' ) && '[' !== $host[0] ) {
		$host = '[' . $host . ']';   // IPv6 address
	}
	$url    = 'https://' . $host . ':' . (int) $o['port'] . $path;
	$pinned = false;
	// The certificate is self-signed, so instead of a certificate authority curl checks that the
	// server's public key is exactly the one in the settings, and hangs up before sending the key if not.
	$hook = function ( $handle, $args, $u ) use ( $url, $o, &$pinned ) {
		if ( $u === $url ) {
			curl_setopt( $handle, CURLOPT_PINNEDPUBLICKEY, $o['pin'] );
			$pinned = true;
		}
	};
	add_action( 'http_api_curl', $hook, 10, 3 );
	$r = wp_remote_get(
		$url,
		array(
			'timeout'     => 30,
			'sslverify'   => false,   // replaced by the pin above
			'redirection' => 0,
			'headers'     => array( 'X-Firedash-Key' => $o['key'] ),
		)
	);
	remove_action( 'http_api_curl', $hook, 10 );
	if ( is_wp_error( $r ) ) {
		return $r;
	}
	if ( ! $pinned ) {
		return new WP_Error( 'firedash_pin', __( 'WordPress did not use curl for the request, so the certificate pin could not be checked.', 'firedash-embed' ) );
	}
	return array(
		'code' => (int) wp_remote_retrieve_response_code( $r ),
		'type' => (string) wp_remote_retrieve_header( $r, 'content-type' ),
		'body' => (string) wp_remote_retrieve_body( $r ),
	);
}

/** firedash_fetch with a short cache, so a busy page doesn't ask the server for the same thing over and over. */
function firedash_cached( $path ) {
	$o   = firedash_opts();
	$ttl = max( 0, (int) $o['cache_minutes'] ) * MINUTE_IN_SECONDS;
	$key = 'firedash_' . md5( (int) get_option( 'firedash_cache_gen', 0 ) . '|' . $path );
	if ( $ttl ) {
		$hit = get_transient( $key );
		if ( is_array( $hit ) ) {
			return $hit;
		}
	}
	$r = firedash_fetch( $path );
	if ( $ttl && is_array( $r ) && 200 === $r['code'] ) {
		set_transient( $key, $r, $ttl );
	}
	return $r;
}

/* ------------------------------------------------------------------ who may see it */

/** True when the visitor may see the dashboard on this post. */
function firedash_can_view( $post_id ) {
	$post = get_post( $post_id );
	if ( ! $post || ! has_shortcode( $post->post_content, 'firedash' ) ) {
		return false;
	}
	if ( 'publish' !== $post->post_status && ! current_user_can( 'edit_post', $post->ID ) ) {
		return false;
	}
	$o = firedash_opts();
	if ( $o['require_password'] && '' === $post->post_password ) {
		return false;   // a page without a password would show the data to everyone
	}
	return ! post_password_required( $post );   // the visitor has entered the page's password
}

/**
 * A dashboard page to open on, as "dept/FD36111598": from a department ID or a dashboard link
 * (…#/dept/FD36111598, #/muni/…, #/county/…, #/state/NY). Returns '' when it isn't one.
 */
function firedash_start( $s ) {
	$s = trim( (string) $s );
	if ( preg_match( '/^FD\d{8}$/', $s ) ) {
		return 'dept/' . $s;
	}
	if ( preg_match( '#(?:^|\#/?)(dept/FD\d{8}|muni/\d{10}|county/\d{5}|state/[A-Z]{2})(?:[/?].*)?$#', $s, $m ) ) {
		return $m[1];
	}
	return '';
}

/* ------------------------------------------------------------------ the shortcode */

add_shortcode( 'firedash', 'firedash_shortcode' );

function firedash_shortcode( $atts = array() ) {
	$atts = shortcode_atts( array( 'start' => '' ), $atts, 'firedash' );
	$post = get_post();
	if ( ! $post ) {
		return '';
	}
	$o = firedash_opts();
	if ( $o['require_password'] && '' === $post->post_password ) {
		if ( current_user_can( 'edit_post', $post->ID ) ) {
			return '<p><strong>' . esc_html__( 'Fire dashboard:', 'firedash-embed' ) . '</strong> '
				. esc_html__( 'this page has to be password protected before the dashboard shows (in the editor: Status & visibility → Visibility → Password protected). Only you see this message.', 'firedash-embed' ) . '</p>';
		}
		return '';
	}
	// [firedash start="FD36111598"] on this page, else the start page from the settings
	$start = firedash_start( $atts['start'] );
	if ( '' === $start ) {
		$start = firedash_start( $o['start'] );
	}
	$src = rest_url( 'firedash/v1/frame/' . $post->ID );
	if ( '' !== $start ) {
		$src = add_query_arg( 'start', $start, $src ) . '#/' . $start;
	}
	$out = '<iframe class="firedash-frame" src="' . esc_url( $src ) . '" title="' . esc_attr__( 'Fire department dashboard', 'firedash-embed' ) . '"'
		. ' style="display:block;width:100%;min-height:700px;border:0" loading="lazy"></iframe>';
	static $script = false;
	if ( ! $script ) {
		$script = true;
		// the dashboard says how tall it is, so the frame grows with it instead of scrolling inside the page
		$out .= "<script>window.addEventListener('message',function(e){if(!e.data||!e.data.firedash)return;"
			. "document.querySelectorAll('iframe.firedash-frame').forEach(function(f){if(f.contentWindow!==e.source)return;"
			. "if(e.data.firedash==='height'){f.style.height=Math.max(300,Math.min(+e.data.h||0,100000))+'px';}"
			. "else if(e.data.firedash==='top'){var r=f.getBoundingClientRect();if(r.top<0)window.scrollBy(0,r.top-16);}});});</script>";
	}
	return $out;
}

/* ------------------------------------------------------------------ the frame and its data */

add_action(
	'rest_api_init',
	function () {
		register_rest_route(
			'firedash/v1',
			'/frame/(?P<post>\d+)',
			array(
				'methods'             => 'GET',
				'callback'            => 'firedash_rest_frame',
				'permission_callback' => '__return_true',   // checked in the callback, so it can answer with a page
			)
		);
		register_rest_route(
			'firedash/v1',
			'/api/(?P<post>\d+)/(?P<path>[A-Za-z0-9/_.\-]+)',
			array(
				'methods'             => 'GET',
				'callback'            => 'firedash_rest_api',
				'permission_callback' => '__return_true',
			)
		);
	}
);

/** Send a response as is (not as WordPress JSON) and stop. */
function firedash_send( $code, $type, $body ) {
	status_header( $code );
	header( 'Content-Type: ' . $type );
	header( 'Cache-Control: private, no-store' );
	header( 'X-Content-Type-Options: nosniff' );
	header( 'X-Robots-Tag: noindex, nofollow' );
	header( 'X-Frame-Options: SAMEORIGIN' );
	header( "Content-Security-Policy: frame-ancestors 'self'" );
	echo $body; // phpcs:ignore WordPress.Security.EscapeOutput -- the dashboard page and its JSON, passed through
	exit;
}

function firedash_rest_frame( WP_REST_Request $req ) {
	$post_id = (int) $req['post'];
	if ( ! firedash_can_view( $post_id ) ) {
		firedash_send( 403, 'text/html; charset=utf-8', '<!DOCTYPE html><p style="font-family:sans-serif">' . esc_html__( 'Enter the page\'s password to see the dashboard.', 'firedash-embed' ) . '</p>' );
	}
	$r = firedash_cached( '/' );
	if ( is_wp_error( $r ) || 200 !== $r['code'] ) {
		$why = is_wp_error( $r ) ? $r->get_error_message() : 'HTTP ' . $r['code'];
		firedash_send( 502, 'text/html; charset=utf-8', '<!DOCTYPE html><p style="font-family:sans-serif">' . esc_html__( 'The dashboard server could not be reached right now.', 'firedash-embed' )
			. ( current_user_can( 'manage_options' ) ? ' (' . esc_html( $why ) . ')' : '' ) . '</p>' );
	}
	$boot = '<meta name="robots" content="noindex,nofollow"><script>window.FIREDASH_API=' . wp_json_encode( rest_url( 'firedash/v1/api/' . $post_id . '/' ) )
		. ';window.FIREDASH_EMBED=true;'
		. ( '' !== firedash_start( $req->get_param( 'start' ) ) ? 'window.FIREDASH_HOME=' . wp_json_encode( '#/' . firedash_start( $req->get_param( 'start' ) ) ) . ';' : '' )
		. '</script>';
	$html = preg_replace( '/<script>/', $boot . '<script>', $r['body'], 1 );
	firedash_send( 200, 'text/html; charset=utf-8', $html );
}

/** The dashboard's JSON requests: only the read-only views it uses, with only the query values it uses. */
function firedash_rest_api( WP_REST_Request $req ) {
	$post_id = (int) $req['post'];
	if ( ! firedash_can_view( $post_id ) ) {
		firedash_send( 403, 'application/json', '{"error":"password required"}' );
	}
	$path = (string) $req['path'];
	$ok   = preg_match( '#^(states\.json|state/[A-Z]{2}\.json|search/[A-Z]{2}\.json|county/\d{5}\.json|muni/\d{10}\.json|town/[A-Z]{2}\.json|dept/FD\d{8}\.json|roads/FD\d{8}\.json|history/(state|county|muni|town|dept)/([A-Z]{2}|\d{5}|\d{10}|FD\d{8})\.json)$#', $path );
	if ( ! $ok ) {
		firedash_send( 404, 'application/json', '{"error":"not found"}' );
	}
	$q = array();
	foreach ( array( 'year' => '/^(19|20)\d\d$/', 'month' => '/^\d{4}-\d{2}$/', 'name' => '/^.{1,80}$/u' ) as $k => $re ) {
		$v = $req->get_param( $k );
		if ( is_string( $v ) && preg_match( $re, $v ) ) {
			$q[ $k ] = $v;
		}
	}
	$r = firedash_cached( '/api/' . $path . ( $q ? '?' . http_build_query( $q, '', '&', PHP_QUERY_RFC3986 ) : '' ) );
	if ( is_wp_error( $r ) ) {
		firedash_send( 502, 'application/json', '{"error":"the dashboard server could not be reached"}' );
	}
	firedash_send( in_array( $r['code'], array( 200, 404 ), true ) ? $r['code'] : 502, 'application/json', $r['body'] );
}

/* ------------------------------------------------------------------ settings */

add_action(
	'admin_menu',
	function () {
		add_options_page( __( 'Fire dashboard', 'firedash-embed' ), __( 'Fire dashboard', 'firedash-embed' ), 'manage_options', 'firedash', 'firedash_settings_page' );
	}
);

add_action(
	'admin_init',
	function () {
		register_setting(
			'firedash',
			FIREDASH_OPT,
			array(
				'type'              => 'array',
				'sanitize_callback' => 'firedash_sanitize',
			)
		);
	}
);

function firedash_sanitize( $in ) {
	$old = firedash_opts();
	$in  = is_array( $in ) ? $in : array();
	$out = $old;

	$host = trim( (string) ( $in['host'] ?? '' ) );
	if ( '' === $host || preg_match( '/^[A-Za-z0-9.\-]{1,253}$|^\[?[0-9A-Fa-f:.]+\]?$/', $host ) ) {
		$out['host'] = trim( $host, '[]' );
	} else {
		add_settings_error( FIREDASH_OPT, 'host', __( 'The address should be an IP address or a host name, without https:// or a port.', 'firedash-embed' ) );
	}

	$port = (int) ( $in['port'] ?? 0 );
	if ( $port >= 1 && $port <= 65535 ) {
		$out['port'] = $port;
	} else {
		add_settings_error( FIREDASH_OPT, 'port', __( 'The port should be a number from 1 to 65535.', 'firedash-embed' ) );
	}

	$key = trim( (string) ( $in['key'] ?? '' ) );
	if ( '' !== $key ) {   // blank keeps the saved key
		if ( preg_match( '/^[A-Za-z0-9_\-]{24,128}$/', $key ) ) {
			$out['key'] = $key;
		} else {
			add_settings_error( FIREDASH_OPT, 'key', __( 'That key doesn\'t look right: copy the whole line from the server.', 'firedash-embed' ) );
		}
	}

	$pin = trim( (string) ( $in['pin'] ?? '' ) );
	if ( '' !== $pin && 0 !== strpos( $pin, 'sha256//' ) ) {
		$pin = 'sha256//' . $pin;
	}
	if ( '' === $pin || preg_match( '#^sha256//[A-Za-z0-9+/]{43}=$#', $pin ) ) {
		$out['pin'] = $pin;
	} else {
		add_settings_error( FIREDASH_OPT, 'pin', __( 'The certificate pin should look like sha256// followed by 44 characters.', 'firedash-embed' ) );
	}

	$out['require_password'] = empty( $in['require_password'] ) ? 0 : 1;
	$out['cache_minutes']    = max( 0, min( 120, (int) ( $in['cache_minutes'] ?? 10 ) ) );

	$start = trim( (string) ( $in['start'] ?? '' ) );
	$out['start'] = firedash_start( $start );
	if ( '' !== $start && '' === $out['start'] ) {
		add_settings_error( FIREDASH_OPT, 'start', __( 'The start page should be a department ID such as FD36111598, or a link copied from the dashboard.', 'firedash-embed' ) );
	}

	update_option( 'firedash_cache_gen', (int) get_option( 'firedash_cache_gen', 0 ) + 1, false );   // forget cached data
	return $out;
}

add_action(
	'admin_post_firedash_test',
	function () {
		if ( ! current_user_can( 'manage_options' ) ) {
			wp_die( esc_html__( 'Not allowed.', 'firedash-embed' ) );
		}
		check_admin_referer( 'firedash_test' );
		$r = firedash_fetch( '/healthz' );
		if ( is_wp_error( $r ) ) {
			$msg = array( 'error', sprintf( __( 'Could not connect: %s', 'firedash-embed' ), $r->get_error_message() ) );
		} elseif ( 401 === $r['code'] ) {
			$msg = array( 'error', __( 'Connected, but the server refused the key. Copy it again from the server.', 'firedash-embed' ) );
		} elseif ( 200 !== $r['code'] ) {
			$msg = array( 'error', sprintf( __( 'The server answered HTTP %d.', 'firedash-embed' ), $r['code'] ) );
		} else {
			$j   = json_decode( $r['body'], true );
			$ip  = is_array( $j ) && isset( $j['from'] ) ? $j['from'] : '?';
			$msg = array( 'success', sprintf( __( 'Connected: certificate pin and key both match. Your server sees this site coming from %s; that is the only address your firewall needs to let in.', 'firedash-embed' ), $ip ) );
		}
		set_transient( 'firedash_test_' . get_current_user_id(), $msg, 120 );
		wp_safe_redirect( admin_url( 'options-general.php?page=firedash' ) );
		exit;
	}
);

function firedash_settings_page() {
	if ( ! current_user_can( 'manage_options' ) ) {
		return;
	}
	$o    = firedash_opts();
	$test = get_transient( 'firedash_test_' . get_current_user_id() );
	delete_transient( 'firedash_test_' . get_current_user_id() );
	?>
	<div class="wrap">
		<h1><?php esc_html_e( 'Fire dashboard', 'firedash-embed' ); ?></h1>
		<?php if ( $test ) : ?>
			<div class="notice notice-<?php echo esc_attr( $test[0] ); ?>"><p><?php echo esc_html( $test[1] ); ?></p></div>
		<?php endif; ?>
		<?php settings_errors( FIREDASH_OPT ); ?>
		<p><?php esc_html_e( 'Where this site gets the dashboard. After installing firedash, the server prints the port and certificate pin; the key is shown on the server with: sudo cat /etc/firedash/api_key', 'firedash-embed' ); ?></p>
		<form method="post" action="options.php">
			<?php settings_fields( 'firedash' ); ?>
			<table class="form-table" role="presentation">
				<tr>
					<th scope="row"><label for="fd-host"><?php esc_html_e( 'Server address', 'firedash-embed' ); ?></label></th>
					<td><input id="fd-host" name="<?php echo esc_attr( FIREDASH_OPT ); ?>[host]" type="text" class="regular-text" value="<?php echo esc_attr( $o['host'] ); ?>" placeholder="203.0.113.5">
						<p class="description"><?php esc_html_e( 'Your public IP address (or a host name that points to it). Your router forwards the port below to the firedash server.', 'firedash-embed' ); ?></p></td>
				</tr>
				<tr>
					<th scope="row"><label for="fd-port"><?php esc_html_e( 'Port', 'firedash-embed' ); ?></label></th>
					<td><input id="fd-port" name="<?php echo esc_attr( FIREDASH_OPT ); ?>[port]" type="number" min="1" max="65535" class="small-text" value="<?php echo esc_attr( $o['port'] ); ?>"></td>
				</tr>
				<tr>
					<th scope="row"><label for="fd-key"><?php esc_html_e( 'Key', 'firedash-embed' ); ?></label></th>
					<td><input id="fd-key" name="<?php echo esc_attr( FIREDASH_OPT ); ?>[key]" type="password" class="regular-text" value="" autocomplete="new-password" placeholder="<?php echo $o['key'] ? esc_attr__( 'saved; leave blank to keep it', 'firedash-embed' ) : ''; ?>"></td>
				</tr>
				<tr>
					<th scope="row"><label for="fd-pin"><?php esc_html_e( 'Certificate pin', 'firedash-embed' ); ?></label></th>
					<td><input id="fd-pin" name="<?php echo esc_attr( FIREDASH_OPT ); ?>[pin]" type="text" class="large-text code" value="<?php echo esc_attr( $o['pin'] ); ?>" placeholder="sha256//…">
						<p class="description"><?php esc_html_e( 'The fingerprint of the server\'s certificate. The connection is refused if it doesn\'t match, so nobody in between can read or change the data.', 'firedash-embed' ); ?></p></td>
				</tr>
				<tr>
					<th scope="row"><?php esc_html_e( 'Password', 'firedash-embed' ); ?></th>
					<td><label><input name="<?php echo esc_attr( FIREDASH_OPT ); ?>[require_password]" type="checkbox" value="1" <?php checked( $o['require_password'] ); ?>>
						<?php esc_html_e( 'Only show the dashboard on password-protected pages', 'firedash-embed' ); ?></label>
						<p class="description"><?php esc_html_e( 'Set the password on the page itself: in the editor, Status & visibility → Visibility → Password protected. Everyone you give it to can see the dashboard.', 'firedash-embed' ); ?></p></td>
				</tr>
				<tr>
					<th scope="row"><label for="fd-start"><?php esc_html_e( 'Start page', 'firedash-embed' ); ?></label></th>
					<td><input id="fd-start" name="<?php echo esc_attr( FIREDASH_OPT ); ?>[start]" type="text" class="regular-text code" value="<?php echo esc_attr( $o['start'] ? '#/' . $o['start'] : '' ); ?>" placeholder="FD36111598">
						<p class="description"><?php esc_html_e( 'The page the dashboard opens on and returns to with Home: a department\'s NERIS ID (shown on its page, such as FD36111598), or a link to a department, town or county copied from the dashboard. Blank opens the state overview. One page can open somewhere else with [firedash start="FD…"].', 'firedash-embed' ); ?></p></td>
				</tr>
				<tr>
					<th scope="row"><label for="fd-cache"><?php esc_html_e( 'Keep data for', 'firedash-embed' ); ?></label></th>
					<td><input id="fd-cache" name="<?php echo esc_attr( FIREDASH_OPT ); ?>[cache_minutes]" type="number" min="0" max="120" class="small-text" value="<?php echo esc_attr( $o['cache_minutes'] ); ?>"> <?php esc_html_e( 'minutes', 'firedash-embed' ); ?>
						<p class="description"><?php esc_html_e( 'Pages already fetched are reused for this long. The data changes once a night.', 'firedash-embed' ); ?></p></td>
				</tr>
			</table>
			<?php submit_button(); ?>
		</form>
		<form method="post" action="<?php echo esc_url( admin_url( 'admin-post.php' ) ); ?>">
			<input type="hidden" name="action" value="firedash_test">
			<?php wp_nonce_field( 'firedash_test' ); ?>
			<?php submit_button( __( 'Test the connection', 'firedash-embed' ), 'secondary', 'submit', false ); ?>
		</form>
		<?php if ( ! function_exists( 'curl_init' ) || ! defined( 'CURLOPT_PINNEDPUBLICKEY' ) ) : ?>
			<div class="notice notice-error inline"><p><?php esc_html_e( 'This server\'s PHP has no curl with certificate pinning, which the plugin needs.', 'firedash-embed' ); ?></p></div>
		<?php endif; ?>
	</div>
	<?php
}
