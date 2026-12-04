/**
 * Registers Cobro Inmediato with the WooCommerce Cart and Checkout blocks.
 *
 * The buyer chooses the method here and pays on the order's payment page, so there are
 * no fields: only the title and the description the merchant wrote in the settings.
 */
( function ( wc, wp ) {
	'use strict';

	if ( ! wc || ! wc.wcBlocksRegistry || ! wc.wcSettings || ! wp || ! wp.element ) {
		return;
	}

	// Where the settings come from depends on the WooCommerce version: newer ones keep every
	// payment method's data together, older ones under a key per method.
	var settings =
		( wc.wcSettings.getPaymentMethodData &&
			wc.wcSettings.getPaymentMethodData( 'cobro_inmediato', null ) ) ||
		wc.wcSettings.getSetting( 'cobro_inmediato_data', {} );
	var decode = wp.htmlEntities.decodeEntities;
	var createElement = wp.element.createElement;
	var title = decode( settings.title || '' );
	var description = decode( settings.description || '' );

	function Description() {
		return createElement( 'div', null, description );
	}

	wc.wcBlocksRegistry.registerPaymentMethod( {
		name: 'cobro_inmediato',
		label: createElement( 'span', null, title ),
		ariaLabel: title,
		content: createElement( Description ),
		edit: createElement( Description ),
		// CoDi moves pesos, and Pey takes at most one million of them in a charge.
		canMakePayment: function ( checkout ) {
			var totals = ( checkout && checkout.cartTotals ) || {};
			var minorUnit = parseInt( totals.currency_minor_unit, 10 );
			var total = parseInt( totals.total_price, 10 );
			if ( totals.currency_code !== 'MXN' ) {
				return false;
			}
			if ( isNaN( total ) || isNaN( minorUnit ) || ! settings.maxAmount ) {
				return true;
			}
			return total <= settings.maxAmount * Math.pow( 10, minorUnit );
		},
		supports: { features: settings.supports || [ 'products' ] },
	} );
} )( window.wc, window.wp );
