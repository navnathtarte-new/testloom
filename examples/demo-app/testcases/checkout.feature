@checkout
Feature: Checkout
  Customers enter their shipping information before placing an order.

  Background:
    Given the "Cotton T-Shirt" is in the cart
    And I open the checkout page

  @ACME-010 @smoke
  Scenario: Successful order
    When I enter first name "Ada", last name "Lovelace" and postal code "SW1A 1AA"
    And I place the order
    Then the page shows "Thank you for your order!"
    And an order number starting with "ACME-" is displayed

  @ACME-011
  Scenario Outline: Required field validation
    When I fill the checkout form leaving <field> empty
    And I place the order
    Then the error "Error: <field> is required" is shown
    And the order is not placed

    Examples:
      | field       |
      | First Name  |
      | Postal Code |
