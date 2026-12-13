<?php
// Deleting the plugin removes its settings (the server address, key and pin).
if ( ! defined( 'WP_UNINSTALL_PLUGIN' ) ) {
	exit;
}
delete_option( 'firedash_embed' );
delete_option( 'firedash_cache_gen' );
